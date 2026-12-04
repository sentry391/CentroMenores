"""Interfaz de escritorio con acceso y bloqueo por inactividad."""

from __future__ import annotations

import sys
import sqlite3
import zipfile
from datetime import datetime, timezone
import hashlib
import mimetypes
import shutil
from pathlib import Path
from uuid import uuid4

from gestion_centro.ui_helpers import ResizableDialog
from PySide6.QtCore import QEvent, QObject, QTimer, Qt, QLockFile, QDateTime, QDate, QUrl
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
    QMainWindow, QMessageBox, QVBoxLayout, QWidget, QHBoxLayout, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QInputDialog, QComboBox,
    QDateTimeEdit, QDateEdit, QTextEdit, QFileDialog, QCheckBox, QTabWidget, QGridLayout, QFrame, QSizePolicy, QScrollArea,
)
from gestion_centro.ui_helpers import configure_table_auto_resize
from sqlalchemy import func, select

from gestion_centro.auth.models import UserAccount, AccessAudit
from gestion_centro.auth.service import (
    AuthStatus, Role, authenticate, create_professional_account,
    admin_create_professional_account, admin_reset_password,
    admin_set_account_active, admin_change_role, admin_set_health_access,
    change_own_password,
)
from gestion_centro.paths import data_paths, ensure_data_directories
from gestion_centro.demo_seed import seed_demo_data
from gestion_centro.persistence.database import build_engine, build_session_factory, session_scope
from gestion_centro.persistence.migrations import upgrade_database_with_backup
from gestion_centro.domain.service import (
    close_expired_diary_days, create_agenda_item, list_agenda_items,
    set_agenda_item_status, has_health_access,
)
from gestion_centro.domain.models import Stay, DiaryEntry, AgendaItem
from gestion_centro.domain.documents import Outing, OutingStay
from gestion_centro.domain.documents import PersonalDocument
from gestion_centro.domain.documents_service import register_document, list_documents, list_document_stays, update_document_metadata
from gestion_centro.operations_ui import AuthorizationsDialog, OutingsDialog
from gestion_centro.backups_ui import BackupDialog
from gestion_centro.persistence.backups import create_backup, recover_interrupted_restore, restoration_pending, ensure_daily_backup, cleanup_backup_workdirs
from gestion_centro.care_ui import EducationDialog, HealthDialog
from gestion_centro.expedientes_ui import ExpedientesDialog
from gestion_centro.maintenance_ui import MaintenanceDialog
from gestion_centro.reports_ui import ReportsDialog
from gestion_centro.diary_ui import DiaryDialog
from gestion_centro.incident_reports_ui import IncidentReportsDialog
from gestion_centro.calendar_ui import CalendarDialog
from gestion_centro.help_ui import HelpDialog
from gestion_centro.domain.communications_service import (
    create_communication, add_communication_contribution, close_communication,
    list_communications, list_communication_contributions, move_communication_to_trash, restore_communication,
    reopen_communication, revise_communication_contribution,
)
from gestion_centro.domain.communications import CommunicationContribution

IDLE_LIMIT_MS = 15 * 60 * 1000


class ResponsiveDashboardGrid(QObject):
    """Recoloca las tarjetas del resumen según el ancho real disponible."""

    def __init__(self, dashboard: QWidget, grid: QGridLayout, cards: list[QWidget]) -> None:
        super().__init__(dashboard)
        self.dashboard = dashboard
        self.grid = grid
        self.cards = cards
        dashboard.installEventFilter(self)
        self.rearrange()

    def eventFilter(self, watched, event):
        if watched is self.dashboard and event.type() == QEvent.Type.Resize:
            self.rearrange()
        return super().eventFilter(watched, event)

    def rearrange(self) -> None:
        columns = 2 if self.dashboard.width() >= 640 else 1
        for card in self.cards:
            self.grid.removeWidget(card)
        for index, card in enumerate(self.cards):
            self.grid.addWidget(card, index // columns, index % columns)
        self.grid.setColumnStretch(0, 1)
        self.grid.setColumnStretch(1, 1 if columns == 2 else 0)


class CredentialsDialog(QDialog):
    def __init__(self, *, first_admin: bool = False, fixed_username: str | None = None, available_accounts: list[tuple[str, str]] | None = None) -> None:
        super().__init__()
        self.first_admin = first_admin
        self.fixed_username = fixed_username
        # En el primer arranque (también en demo) se debe crear un administrador.
        # No mostrar entonces el selector de cuentas de educadores precargadas.
        self.available_accounts = [] if first_admin else (available_accounts or [])
        self.setWindowTitle("Crear administrador inicial" if first_admin else "Iniciar sesión")
        self.username = QLineEdit(fixed_username or "")
        self.username.setMaxLength(80)
        self.username.setReadOnly(fixed_username is not None or bool(self.available_accounts))
        self.account_selector = QComboBox()
        for display_name, account_username in self.available_accounts:
            self.account_selector.addItem(display_name, account_username)
        if self.available_accounts:
            self.username.setText(self.account_selector.currentData() or "")
            self.account_selector.currentIndexChanged.connect(
                lambda _index: self.username.setText(self.account_selector.currentData() or "")
            )
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.name = QLineEdit()
        self.name.setMaxLength(160)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        if first_admin:
            form.addRow("Nombre profesional", self.name)
        if self.available_accounts:
            form.addRow("Selecciona tu cuenta", self.account_selector)
        form.addRow("Usuario", self.username)
        form.addRow("Contraseña", self.password)
        layout.addLayout(form)
        if first_admin:
            note = QLabel("La contraseña debe tener al menos 12 caracteres. El administrador podrá restablecerla si se pierde.")
            note.setWordWrap(True)
            layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> tuple[str, str, str]:
        return self.name.text().strip(), self.username.text().strip(), self.password.text()

    def accept(self) -> None:
        name, username, password = self.values()
        if not username or not password or (self.first_admin and not name):
            QMessageBox.warning(self, "Datos incompletos", "Completa todos los campos.")
            return
        if self.first_admin and len(password) < 12:
            QMessageBox.warning(self, "Contraseña insuficiente", "Usa al menos 12 caracteres.")
            return
        super().accept()


class IdleMonitor(QObject):
    """Reinicia el contador ante actividad y bloquea tras 15 minutos."""

    ACTIVITY_EVENTS = {
        QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
        QEvent.Type.MouseMove, QEvent.Type.KeyPress, QEvent.Type.KeyRelease,
        QEvent.Type.Wheel, QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate,
    }

    def __init__(self, app: QApplication, on_timeout) -> None:
        super().__init__(app)
        self.app = app
        self.on_timeout = on_timeout
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(IDLE_LIMIT_MS)
        self.timer.timeout.connect(self._timeout)
        app.installEventFilter(self)
        self.timer.start()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() in self.ACTIVITY_EVENTS and self.timer.isActive():
            self.timer.start()
        return False

    def _timeout(self) -> None:
        self.app.removeEventFilter(self)
        self.on_timeout()

    def resume(self) -> None:
        self.app.installEventFilter(self)
        self.timer.start()

    def stop(self) -> None:
        self.timer.stop()
        self.app.removeEventFilter(self)



class AccountManagementDialog(ResizableDialog):
    def __init__(self, factory, actor_id: str) -> None:
        super().__init__()
        self.factory, self.actor_id = factory, actor_id
        self.setWindowTitle("Administración de cuentas")
        self.resize(760, 420)
        layout = QVBoxLayout(self)
        self.table = QTableWidget(0, 4)
        configure_table_auto_resize(self.table)
        self.table.setHorizontalHeaderLabels(["Profesional", "Usuario", "Perfil", "Estado"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)
        actions = QHBoxLayout()
        for label, callback in [("Crear cuenta", self.create_account),
            ("Restablecer contraseña", self.reset_password),
            ("Cambiar perfil", self.change_role),
            ("Activar / desactivar", self.toggle_active)]:
            button = QPushButton(label)
            button.clicked.connect(callback)
            actions.addWidget(button)
        layout.addLayout(actions)
        self.refresh()

    def refresh(self) -> None:
        with session_scope(self.factory) as session:
            accounts = session.scalars(select(UserAccount).order_by(UserAccount.username)).all()
            rows = [(a.id, a.professional.display_name, a.username,
                "Administrador" if a.role == Role.ADMIN.value else "Educador",
                "Activa" if a.active and a.professional.active else "Inactiva") for a in accounts]
        self.table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            account_id, *display = values
            for col, value in enumerate(display):
                item = QTableWidgetItem(value)
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, account_id)
                self.table.setItem(row, col, item)

    def selected_account_id(self) -> str | None:
        row = self.table.currentRow()
        item = self.table.item(row, 0) if row >= 0 else None
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def create_account(self) -> None:
        name, ok = QInputDialog.getText(self, "Nueva cuenta", "Nombre profesional:")
        if not ok or not name.strip(): return
        username, ok = QInputDialog.getText(self, "Nueva cuenta", "Usuario:")
        if not ok or not username.strip(): return
        password, ok = QInputDialog.getText(self, "Nueva cuenta", "Contraseña (mínimo 12 caracteres):", QLineEdit.EchoMode.Password)
        if not ok: return
        role_text, ok = QInputDialog.getItem(self, "Nueva cuenta", "Perfil:", ["Educador", "Administrador"], 0, False)
        if not ok: return
        try:
            with session_scope(self.factory) as session:
                admin_create_professional_account(session, actor_account_id=self.actor_id,
                    display_name=name, username=username, password=password,
                    role=Role.ADMIN if role_text == "Administrador" else Role.EDUCATOR)
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo crear la cuenta", str(exc))

    def reset_password(self) -> None:
        target_id = self.selected_account_id()
        if not target_id:
            QMessageBox.information(self, "Selecciona una cuenta", "Selecciona primero una cuenta.")
            return
        password, ok = QInputDialog.getText(self, "Restablecer contraseña",
            "Nueva contraseña (mínimo 12 caracteres):", QLineEdit.EchoMode.Password)
        if not ok: return
        try:
            with session_scope(self.factory) as session:
                admin_reset_password(session, actor_account_id=self.actor_id,
                    target_account_id=target_id, new_password=password)
            QMessageBox.information(self, "Contraseña restablecida", "La nueva contraseña se ha guardado.")
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo restablecer", str(exc))

    def change_role(self) -> None:
        target_id = self.selected_account_id()
        if not target_id:
            QMessageBox.information(self, "Selecciona una cuenta", "Selecciona primero una cuenta.")
            return
        role_text, ok = QInputDialog.getItem(self, "Cambiar perfil", "Nuevo perfil:",
            ["Educador", "Administrador"], 0, False)
        if not ok: return
        try:
            with session_scope(self.factory) as session:
                admin_change_role(session, actor_account_id=self.actor_id,
                    target_account_id=target_id,
                    role=Role.ADMIN if role_text == "Administrador" else Role.EDUCATOR)
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo cambiar el perfil", str(exc))

    def toggle_health_access(self) -> None:
        target_id = self.selected_account_id()
        if not target_id:
            QMessageBox.information(self, "Selecciona una cuenta", "Selecciona primero una cuenta.")
            return
        row = self.table.currentRow()
        allowed = self.table.item(row, 3).text() == "Autorizado"
        action = "retirar" if allowed else "conceder"
        answer = QMessageBox.warning(
            self, "Autorización sanitaria",
            f"¿Quieres {action} el acceso a información sanitaria de esta cuenta? "
            "Este permiso es independiente del perfil administrador y quedará auditado.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            with session_scope(self.factory) as session:
                admin_set_health_access(
                    session, actor_account_id=self.actor_id,
                    target_account_id=target_id, allowed=not allowed,
                )
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo cambiar el permiso", str(exc))

    def toggle_active(self) -> None:
        target_id = self.selected_account_id()
        if not target_id:
            QMessageBox.information(self, "Selecciona una cuenta", "Selecciona primero una cuenta.")
            return
        row = self.table.currentRow()
        active = self.table.item(row, 4).text() == "Activa"
        action = "desactivar" if active else "activar"
        if QMessageBox.question(self, "Confirmar operación", f"¿Quieres {action} esta cuenta?") != QMessageBox.StandardButton.Yes:
            return
        try:
            with session_scope(self.factory) as session:
                admin_set_account_active(session, actor_account_id=self.actor_id,
                    target_account_id=target_id, active=not active)
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo cambiar el estado", str(exc))


class AgendaDialog(ResizableDialog):
    """Agenda compartida con asignación individual y filtros básicos."""

    KIND_LABELS = {
        "task": "Tarea", "appointment": "Cita", "activity": "Actividad",
        "meeting": "Reunión", "call": "Llamada", "contact": "Contacto",
        "vaccine": "Vacuna", "birthday": "Cumpleaños", "event": "Evento",
    }
    STATUS_LABELS = {
        "pending": "Pendiente", "in_progress": "En curso",
        "done": "Completada", "cancelled": "Cancelada",
    }

    def __init__(self, factory, actor_id: str) -> None:
        super().__init__()
        self.factory, self.actor_id = factory, actor_id
        with session_scope(factory) as session:
            self.health_access = has_health_access(session, actor_account_id=actor_id)
        self.setWindowTitle("Agenda común y tareas")
        self.resize(980, 640)
        layout = QVBoxLayout(self)
        intro = QLabel("Planifica tareas, citas y actividades del centro. Puedes asignarlas a todo el equipo o a un profesional y mantener su estado actualizado.")
        intro.setWordWrap(True)
        intro.setObjectName("formIntro")
        layout.addWidget(intro)
        form = QFormLayout()
        self.kind = QComboBox()
        for key, label in self.KIND_LABELS.items():
            if key != "vaccine" or self.health_access:
                self.kind.addItem(label, key)
        self.title = QLineEdit()
        self.title.setMaxLength(180)
        self.description = QTextEdit()
        self.description.setMinimumHeight(110)
        self.description.setPlaceholderText("Escribe una descripción; las líneas se ajustan automáticamente.")
        self.starts = QDateTimeEdit()
        self.starts.setCalendarPopup(True)
        self.starts.setDisplayFormat("dd/MM/yyyy HH:mm")
        self.starts.setDateTime(QDateTime.currentDateTime())
        self.assignment = QComboBox()
        self.assignment.addItem("Todo el equipo", "team")
        self.assignment.addItem("Una persona", "individual")
        self.assignee = QComboBox()
        with session_scope(factory) as session:
            accounts = session.scalars(select(UserAccount).where(
                UserAccount.active.is_(True)).order_by(UserAccount.username)).all()
            for account in accounts:
                if account.professional.active:
                    self.assignee.addItem(account.professional.display_name, account.id)
        self.assignee.setEnabled(False)
        self.assignment.currentIndexChanged.connect(
            lambda: self.assignee.setEnabled(self.assignment.currentData() == "individual"))
        form.addRow("Tipo", self.kind)
        form.addRow("Título", self.title)
        form.addRow("Descripción", self.description)
        form.addRow("Fecha y hora", self.starts)
        form.addRow("Asignación", self.assignment)
        form.addRow("Responsable individual", self.assignee)
        layout.addLayout(form)
        create = QPushButton("Añadir a la agenda")
        create.clicked.connect(self.create_item)
        layout.addWidget(create)

        filters = QHBoxLayout()
        self.kind_filter = QComboBox()
        self.kind_filter.addItem("Todos los tipos", None)
        for key, label in self.KIND_LABELS.items():
            if key != "vaccine" or self.health_access:
                self.kind_filter.addItem(label, key)
        self.status_filter = QComboBox()
        self.status_filter.addItem("Todos los estados", None)
        for key, label in self.STATUS_LABELS.items():
            self.status_filter.addItem(label, key)
        self.kind_filter.currentIndexChanged.connect(self.refresh)
        self.status_filter.currentIndexChanged.connect(self.refresh)
        filters.addWidget(QLabel("Filtrar tipo"))
        filters.addWidget(self.kind_filter)
        filters.addWidget(QLabel("Filtrar estado"))
        filters.addWidget(self.status_filter)
        layout.addLayout(filters)

        self.table = QTableWidget(0, 5)
        configure_table_auto_resize(self.table)
        self.table.setHorizontalHeaderLabels(["Fecha", "Tipo / título", "Estado", "Asignación", "Responsable"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)
        actions = QHBoxLayout()
        self.status = QComboBox()
        for key, label in self.STATUS_LABELS.items():
            self.status.addItem(label, key)
        actions.addWidget(self.status)
        update = QPushButton("Cambiar estado")
        update.clicked.connect(self.change_status)
        actions.addWidget(update)
        refresh = QPushButton("Actualizar")
        refresh.clicked.connect(self.refresh)
        actions.addWidget(refresh)
        layout.addLayout(actions)
        self.refresh()

    def refresh(self) -> None:
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        with session_scope(self.factory) as session:
            items = list_agenda_items(session, actor_account_id=self.actor_id, start=now - timedelta(days=365),
                end=now + timedelta(days=730), kind=self.kind_filter.currentData(),
                status=self.status_filter.currentData())
            rows = []
            for item in items:
                assignee = session.get(UserAccount, item.assigned_account_id) if item.assigned_account_id else None
                responsible = (assignee.professional.display_name
                    if assignee and assignee.professional else "—")
                rows.append((item.id, item.starts_at.astimezone().strftime("%d/%m/%Y %H:%M"),
                    f"{self.KIND_LABELS.get(item.kind, item.kind)} · {item.title}",
                    self.STATUS_LABELS.get(item.status, item.status),
                    "Equipo" if item.assignment_scope == "team" else "Individual",
                    responsible))
        self.table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            item_id, *display = values
            for col, value in enumerate(display):
                cell = QTableWidgetItem(value)
                if col == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, item_id)
                self.table.setItem(row, col, cell)

    def create_item(self) -> None:
        from datetime import timezone
        title = self.title.text().strip()
        if not title:
            QMessageBox.warning(self, "Falta el título", "El título es obligatorio.")
            return
        scope = self.assignment.currentData()
        if scope == "individual" and not self.assignee.currentData():
            QMessageBox.warning(self, "Falta responsable", "Selecciona el profesional responsable.")
            return
        local_value = self.starts.dateTime().toPython()
        starts_at = local_value.astimezone(timezone.utc) if local_value.tzinfo else local_value.astimezone().astimezone(timezone.utc)
        try:
            with session_scope(self.factory) as session:
                create_agenda_item(session, actor_account_id=self.actor_id,
                    kind=self.kind.currentData(), title=title, description=self.description.toPlainText(),
                    starts_at=starts_at, assignment_scope=scope,
                    assigned_account_id=self.assignee.currentData() if scope == "individual" else None)
            self.title.clear()
            self.description.clear()
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo guardar", str(exc))

    def change_status(self) -> None:
        row = self.table.currentRow()
        cell = self.table.item(row, 0) if row >= 0 else None
        if cell is None:
            QMessageBox.information(self, "Selecciona un elemento", "Selecciona primero una tarea o cita.")
            return
        try:
            with session_scope(self.factory) as session:
                set_agenda_item_status(session, actor_account_id=self.actor_id,
                    item_id=cell.data(Qt.ItemDataRole.UserRole), status=self.status.currentData())
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo cambiar el estado", str(exc))


class CommunicationsDialog(ResizableDialog):
    """Bandeja compartida con lectura cronológica, papelera y reapertura admin."""
    def __init__(self, factory, actor_id: str) -> None:
        super().__init__()
        self.factory, self.actor_id = factory, actor_id
        self.show_trash = False
        self.setWindowTitle("Comunicaciones internas")
        self.resize(900, 600)
        layout = QVBoxLayout(self)
        intro = QLabel("Bandeja compartida del equipo. Abre una comunicación para consultar sus aportaciones; las rectificaciones se añaden vinculadas y conservan el contenido original. No incluyas datos sanitarios ni detalles clínicos: utiliza la ficha sanitaria autorizada.")
        intro.setWordWrap(True)
        intro.setObjectName("formIntro")
        layout.addWidget(intro)
        self.table = QTableWidget(0, 4)
        configure_table_auto_resize(self.table)
        self.table.setHorizontalHeaderLabels(["Título", "Estado", "Última actualización", "Creada por"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)
        actions = QGridLayout()
        controls = [
            ("Nueva comunicación", self.create_item), ("Ver aportaciones", self.view_notes),
            ("Añadir aportación", self.add_note), ("Rectificar mi aportación", self.revise_note), ("Cerrar", self.close_item),
            ("Enviar a papelera", self.trash_item), ("Reabrir", self.reopen_item),
            ("Papelera / bandeja", self.toggle_trash), ("Recuperar", self.restore_item),
            ("Actualizar", self.refresh),
        ]
        for index, (label, callback) in enumerate(controls):
            button = QPushButton(label)
            button.setMinimumHeight(38)
            button.clicked.connect(callback)
            actions.addWidget(button, index // 5, index % 5)
        layout.addLayout(actions)
        self.refresh()

    def refresh(self) -> None:
        with session_scope(self.factory) as session:
            items = list_communications(session, actor_account_id=self.actor_id, include_trash=self.show_trash)
            rows = [(x.id, x.title, "En papelera" if x.deleted_at else
                ("Abierta" if x.status == "draft" else "Cerrada"),
                x.updated_at.astimezone().strftime("%d/%m/%Y %H:%M"),
                x.created_by_name_snapshot) for x in items]
        self.table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            item_id, *display = values
            for col, value in enumerate(display):
                cell = QTableWidgetItem(value)
                if col == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, item_id)
                self.table.setItem(row, col, cell)

    def selected_id(self):
        row = self.table.currentRow()
        cell = self.table.item(row, 0) if row >= 0 else None
        return cell.data(Qt.ItemDataRole.UserRole) if cell else None

    def create_item(self) -> None:
        title, ok = QInputDialog.getText(self, "Nueva comunicación", "Título:")
        if not ok or not title.strip(): return
        content, ok = QInputDialog.getMultiLineText(self, "Nueva comunicación", "Primera aportación (sin datos sanitarios ni detalles clínicos):")
        if not ok or not content.strip(): return
        try:
            with session_scope(self.factory) as session:
                create_communication(session, actor_account_id=self.actor_id, title=title, content=content)
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo guardar", str(exc))

    def view_notes(self) -> None:
        item_id = self.selected_id()
        if not item_id: return
        with session_scope(self.factory) as session:
            notes = list_communication_contributions(
                session, actor_account_id=self.actor_id, communication_id=item_id)
            lines = [f"{n.created_at.astimezone().strftime('%d/%m/%Y %H:%M')} · {n.author_name_snapshot}\n{n.content}" for n in notes]
        QMessageBox.information(self, "Historial de aportaciones", "\n\n".join(lines) or "Sin aportaciones.")

    def add_note(self) -> None:
        item_id = self.selected_id()
        if not item_id:
            QMessageBox.information(self, "Selecciona", "Selecciona una comunicación.")
            return
        content, ok = QInputDialog.getMultiLineText(self, "Aportación", "Texto (sin datos sanitarios ni detalles clínicos):")
        if not ok or not content.strip(): return
        try:
            with session_scope(self.factory) as session:
                add_communication_contribution(session, actor_account_id=self.actor_id,
                    communication_id=item_id, content=content)
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo añadir", str(exc))

    def revise_note(self) -> None:
        item_id = self.selected_id()
        if not item_id:
            QMessageBox.information(self, "Selecciona", "Selecciona una comunicación.")
            return
        with session_scope(self.factory) as session:
            notes = list_communication_contributions(
                session, actor_account_id=self.actor_id, communication_id=item_id)
            choices = [(n.id, f"{n.created_at.astimezone().strftime('%d/%m/%Y %H:%M')} · {n.author_name_snapshot} · {n.content[:90]}") for n in notes]
            actor = session.get(UserAccount, self.actor_id)
            choices = [(note_id, label) for note_id, label in choices
                       if actor and any(n.id == note_id and n.author_account_id == actor.id for n in notes)]
        if not choices:
            QMessageBox.information(self, "Sin aportaciones propias", "No hay aportaciones tuyas que puedas rectificar.")
            return
        labels = [label for _, label in choices]
        selected, ok = QInputDialog.getItem(self, "Rectificar aportación", "Elige tu aportación:", labels, 0, False)
        if not ok:
            return
        note_id = choices[labels.index(selected)][0]
        content, ok = QInputDialog.getMultiLineText(self, "Rectificación", "Escribe la rectificación vinculada:")
        if not ok or not content.strip():
            return
        try:
            with session_scope(self.factory) as session:
                revise_communication_contribution(session, actor_account_id=self.actor_id,
                    contribution_id=note_id, corrected_content=content)
            self.refresh()
            QMessageBox.information(self, "Rectificación guardada", "Se ha añadido una nueva aportación vinculada. El texto original se conserva.")
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo rectificar", str(exc))

    def close_item(self) -> None:
        item_id = self.selected_id()
        if not item_id: return
        reason, ok = QInputDialog.getText(self, "Cerrar comunicación", "Motivo:")
        if not ok or not reason.strip(): return
        try:
            with session_scope(self.factory) as session:
                close_communication(session, actor_account_id=self.actor_id,
                    communication_id=item_id, reason=reason)
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo cerrar", str(exc))

    def trash_item(self) -> None:
        item_id = self.selected_id()
        if not item_id: return
        if QMessageBox.question(self, "Papelera", "¿Enviar esta comunicación a la papelera?") != QMessageBox.StandardButton.Yes:
            return
        try:
            with session_scope(self.factory) as session:
                move_communication_to_trash(session, actor_account_id=self.actor_id, communication_id=item_id)
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo mover", str(exc))

    def toggle_trash(self) -> None:
        self.show_trash = not self.show_trash
        self.refresh()

    def restore_item(self) -> None:
        item_id = self.selected_id()
        if not item_id: return
        try:
            with session_scope(self.factory) as session:
                restore_communication(session, actor_account_id=self.actor_id, communication_id=item_id)
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo recuperar", str(exc))

    def reopen_item(self) -> None:
        item_id = self.selected_id()
        if not item_id: return
        reason, ok = QInputDialog.getText(self, "Reabrir comunicación", "Motivo (solo administración):")
        if not ok or not reason.strip(): return
        try:
            with session_scope(self.factory) as session:
                reopen_communication(session, actor_account_id=self.actor_id,
                    communication_id=item_id, reason=reason)
            self.refresh()
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo reabrir", str(exc))


class DocumentsDialog(ResizableDialog):
    """Registro y consulta de documentos personales con almacenamiento portable."""
    CATEGORIES = {
        "Identificación": "identity", "Sanitaria": "health",
        "Administrativa": "administrative", "Educativa": "education",
        "Familiar": "family", "Otros": "other",
    }

    def __init__(self, factory, actor_id: str, paths, minor_id: str | None = None) -> None:
        super().__init__()
        self.factory, self.actor_id, self.paths = factory, actor_id, paths
        self.minor_id = minor_id
        self.setWindowTitle("Documentación personal")
        self.resize(900, 540)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.stay = QComboBox()
        with session_scope(factory) as session:
            stays = list_document_stays(session, actor_account_id=actor_id)
            if minor_id is not None:
                stays = [stay for stay in stays if stay.minor_id == minor_id]
            values = [(s.id, f"{(s.minor.nif_nie or s.minor.passport_number or 'Sin NIF/NIE')} · {s.minor.given_names} {s.minor.family_names} · {s.started_on.strftime('%d/%m/%Y')} · {'Activa' if s.status == 'active' else 'Cerrada'}") for s in stays]
        for stay_id, label in values:
            self.stay.addItem(label, stay_id)
        self.category = QComboBox()
        for label, key in self.CATEGORIES.items():
            self.category.addItem(label, key)
        self.title = QLineEdit()
        self.title.setMaxLength(180)
        self.supersedes = QComboBox()
        self.supersedes.addItem("Documento nuevo (versión 1)", None)
        self.expiry = QDateEdit(QDate.currentDate().addYears(1))
        self.expiry.setCalendarPopup(True)
        self.no_expiry = QCheckBox("Sin caducidad")
        self.notes = QTextEdit()
        self.notes.setMinimumHeight(100)
        self.notes.setPlaceholderText("Añade las observaciones necesarias; puedes escribir varias líneas.")
        self.file_label = QLabel("Ningún archivo seleccionado")
        self.selected_file: Path | None = None
        choose = QPushButton("Seleccionar archivo…")
        choose.clicked.connect(self.choose_file)
        form.addRow("Expediente / estancia", self.stay)
        form.addRow("Categoría", self.category)
        form.addRow("Título", self.title)
        form.addRow("Sustituye a (nueva versión)", self.supersedes)
        form.addRow("Caduca el", self.expiry)
        form.addRow("", self.no_expiry)
        form.addRow("Notas", self.notes)
        form.addRow("Archivo", choose)
        form.addRow("Seleccionado", self.file_label)
        layout.addLayout(form)
        save = QPushButton("Guardar documento")
        save.clicked.connect(self.save_document)
        layout.addWidget(save)
        self.table = QTableWidget(0, 5)
        configure_table_auto_resize(self.table)
        self.table.setHorizontalHeaderLabels(["Título", "Categoría", "Archivo", "Versión", "Caducidad"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)
        actions = QHBoxLayout()
        open_button = QPushButton("Abrir documento seleccionado")
        open_button.clicked.connect(self.open_selected)
        edit_button = QPushButton("Editar datos del documento")
        edit_button.clicked.connect(self.edit_metadata)
        actions.addWidget(open_button)
        actions.addWidget(edit_button)
        layout.addLayout(actions)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.stay.currentIndexChanged.connect(self.refresh)
        self.category.currentIndexChanged.connect(self.refresh_supersedes)
        self.refresh()

    def refresh_supersedes(self):
        selected = self.supersedes.currentData()
        self.supersedes.blockSignals(True)
        self.supersedes.clear()
        self.supersedes.addItem("Documento nuevo (versión 1)", None)
        stay_id = self.stay.currentData()
        if stay_id:
            with session_scope(self.factory) as session:
                docs = [doc for doc in list_documents(
                    session, actor_account_id=self.actor_id, stay_id=stay_id)
                    if doc.category == self.category.currentData()]
                for doc in docs:
                    self.supersedes.addItem(
                        f"{doc.title} · v{doc.version} · {doc.original_filename}",
                        doc.id
                    )
        index = self.supersedes.findData(selected)
        self.supersedes.setCurrentIndex(index if index >= 0 else 0)
        self.supersedes.blockSignals(False)

    def choose_file(self):
        filename, _ = QFileDialog.getOpenFileName(self, "Seleccionar documento")
        if filename:
            self.selected_file = Path(filename)
            self.file_label.setText(self.selected_file.name)

    def refresh(self):
        stay_id = self.stay.currentData()
        if not stay_id:
            self.table.setRowCount(0)
            self.refresh_supersedes()
            return
        self.refresh_supersedes()
        with session_scope(self.factory) as session:
            docs = list_documents(session, actor_account_id=self.actor_id, stay_id=stay_id)
            rows = [(d.id, d.title, d.category, d.original_filename, str(d.version),
                     d.expires_on.strftime("%d/%m/%Y") if d.expires_on else "—") for d in docs]
        self.table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            doc_id, *display = values
            for col, value in enumerate(display):
                cell = QTableWidgetItem(value)
                if col == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, doc_id)
                self.table.setItem(row, col, cell)

    def open_selected(self):
        row = self.table.currentRow()
        cell = self.table.item(row, 0) if row >= 0 else None
        if cell is None:
            QMessageBox.information(self, "Selecciona", "Selecciona un documento.")
            return
        try:
            with session_scope(self.factory) as session:
                doc = session.get(PersonalDocument, cell.data(Qt.ItemDataRole.UserRole))
                if doc is None:
                    raise ValueError("El documento ya no existe.")
                visible_documents = list_documents(
                    session, actor_account_id=self.actor_id, stay_id=doc.stay_id)
                if doc.id not in {item.id for item in visible_documents}:
                    raise PermissionError("No tienes autorización para consultar este documento.")
                relative = Path(doc.relative_path)
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("La ruta del documento no es segura.")
                target = (self.paths.root / relative).resolve()
                if self.paths.root.resolve() not in target.parents or not target.is_file():
                    raise ValueError("No se encuentra el archivo dentro de la carpeta portable.")
                with target.open("rb") as stream:
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
                if actual != doc.sha256:
                    raise ValueError("El hash no coincide. El archivo puede haber sido alterado.")
                actor = session.get(UserAccount, self.actor_id)
                if actor is None or not actor.active or not actor.professional.active:
                    raise PermissionError("La cuenta o el profesional ya no están activos.")
                session.add(AccessAudit(account_id=actor.id,
                    username_snapshot=actor.username, event="personal_document_opened",
                    details=f"{doc.id}; estancia:{doc.stay_id}"))
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
                raise OSError("Windows no ha podido abrir el documento.")
        except Exception as exc:
            QMessageBox.warning(self, "No se pudo abrir", str(exc))

    def edit_metadata(self):
        row = self.table.currentRow()
        cell = self.table.item(row, 0) if row >= 0 else None
        if cell is None:
            QMessageBox.information(self, "Selecciona documento", "Selecciona primero un documento.")
            return
        document_id = cell.data(Qt.ItemDataRole.UserRole)
        try:
            with session_scope(self.factory) as session:
                document = session.get(PersonalDocument, document_id)
                if document is None:
                    raise ValueError("El documento ya no existe.")
                values = {
                    "category": document.category, "title": document.title,
                    "document_date": document.document_date, "expires_on": document.expires_on,
                    "notes": document.notes or "",
                }
            dialog = QDialog(self)
            dialog.setWindowTitle("Editar datos del documento")
            dialog.resize(540, 420)
            form = QFormLayout(dialog)
            category = QComboBox()
            for label, key in self.CATEGORIES.items():
                category.addItem(label, key)
            category.setCurrentIndex(max(0, category.findData(values["category"])))
            title = QLineEdit(values["title"])
            document_date = QDateEdit(QDate.currentDate())
            document_date.setCalendarPopup(True)
            no_document_date = QCheckBox("Sin fecha documental")
            if values["document_date"]:
                day = values["document_date"]
                document_date.setDate(QDate(day.year, day.month, day.day))
            else:
                no_document_date.setChecked(True)
            document_date.setEnabled(not no_document_date.isChecked())
            no_document_date.toggled.connect(lambda checked: document_date.setEnabled(not checked))
            expires = QDateEdit(QDate.currentDate())
            expires.setCalendarPopup(True)
            no_expiry = QCheckBox("Sin caducidad")
            if values["expires_on"]:
                day = values["expires_on"]
                expires.setDate(QDate(day.year, day.month, day.day))
            else:
                no_expiry.setChecked(True)
            expires.setEnabled(not no_expiry.isChecked())
            no_expiry.toggled.connect(lambda checked: expires.setEnabled(not checked))
            notes = QTextEdit()
            notes.setPlainText(values["notes"])
            form.addRow("Categoría", category)
            form.addRow("Título", title)
            form.addRow("Fecha del documento", document_date)
            form.addRow("", no_document_date)
            form.addRow("Caducidad", expires)
            form.addRow("", no_expiry)
            form.addRow("Notas", notes)
            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
            )
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            form.addRow(buttons)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            with session_scope(self.factory) as session:
                update_document_metadata(
                    session, actor_account_id=self.actor_id, document_id=document_id,
                    category=category.currentData(), title=title.text(),
                    document_date=None if no_document_date.isChecked() else document_date.date().toPython(),
                    expires_on=None if no_expiry.isChecked() else expires.date().toPython(),
                    notes=notes.toPlainText(),
                )
            self.refresh()
            QMessageBox.information(self, "Documento actualizado", "Los metadatos se han actualizado y el archivo original se conserva.")
        except (ValueError, PermissionError) as exc:
            QMessageBox.warning(self, "No se pudo editar", str(exc))

    def save_document(self):
        stay_id = self.stay.currentData()
        if not stay_id or self.selected_file is None or not self.selected_file.is_file():
            QMessageBox.warning(self, "Faltan datos", "Selecciona una estancia y un archivo válido.")
            return
        title = self.title.text().strip()
        if not title:
            QMessageBox.warning(self, "Falta el título", "El título documental es obligatorio.")
            return
        source = self.selected_file
        if source.stat().st_size <= 0 or source.stat().st_size > 25 * 1024 * 1024:
            QMessageBox.warning(self, "Tamaño no permitido", "El archivo debe ocupar entre 1 byte y 25 MB.")
            return
        relative_dir = Path(str(uuid4()))
        target_dir = self.paths.documents / relative_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / source.name
        registered = False
        try:
            shutil.copy2(source, target)
            with target.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            relative_path = target.relative_to(self.paths.root).as_posix()
            mime_type = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
            with session_scope(self.factory) as session:
                register_document(
                    session, actor_account_id=self.actor_id, stay_id=stay_id,
                    category=self.category.currentData(), title=title,
                    original_filename=source.name, relative_path=relative_path,
                    mime_type=mime_type, size_bytes=target.stat().st_size,
                    sha256=digest, expires_on=None if self.no_expiry.isChecked() else self.expiry.date().toPython(),
                    notes=self.notes.toPlainText(), supersedes_id=self.supersedes.currentData(),
                )
            registered = True
        except Exception as exc:
            if not registered:
                target.unlink(missing_ok=True)
                try:
                    target_dir.rmdir()
                except OSError:
                    pass
            QMessageBox.warning(self, "No se pudo guardar", str(exc))
            return

        self.title.clear()
        self.notes.clear()
        self.selected_file = None
        self.file_label.setText("Ningún archivo seleccionado")
        try:
            self.refresh()
        except Exception as exc:
            QMessageBox.warning(self, "Documento guardado",
                "El documento se guardó correctamente, pero no se pudo actualizar la lista. "
                "Pulsa Actualizar al volver a abrir la documentación. Detalle: " + str(exc))


class MainWindow(QMainWindow):
    """Inicio simplificado: prioriza el trabajo del turno y agrupa el resto."""

    def __init__(self, display_name: str, role: Role, factory=None, account_id: str | None = None, paths=None) -> None:
        super().__init__()
        self.setWindowTitle("Gestión del Centro")
        self.resize(1100, 720)
        self.setMinimumSize(900, 600)

        page = QWidget()
        layout = QVBoxLayout(page)
        self.logout_requested = False
        heading = QLabel("Gestión del Centro")
        heading.setStyleSheet("font-size: 22px; font-weight: 600;")
        layout.addWidget(heading)
        layout.addWidget(QLabel(
            f"Sesión iniciada: {display_name} · Perfil: "
            f"{'Administrador' if role is Role.ADMIN else 'Educador'}"
        ))

        top_actions = QHBoxLayout()
        if callable(factory) and account_id is not None:
            change_password_button = QPushButton("Cambiar contraseña")
            def change_password():
                dialog = QDialog(self)
                dialog.setWindowTitle("Cambiar mi contraseña")
                form = QFormLayout(dialog)
                current_password = QLineEdit()
                current_password.setEchoMode(QLineEdit.EchoMode.Password)
                new_password = QLineEdit()
                new_password.setEchoMode(QLineEdit.EchoMode.Password)
                confirm_password = QLineEdit()
                confirm_password.setEchoMode(QLineEdit.EchoMode.Password)
                form.addRow("Contraseña actual", current_password)
                form.addRow("Nueva contraseña (mínimo 12 caracteres)", new_password)
                form.addRow("Repetir nueva contraseña", confirm_password)
                buttons = QDialogButtonBox(
                    QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
                )
                buttons.accepted.connect(dialog.accept)
                buttons.rejected.connect(dialog.reject)
                form.addRow(buttons)
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return
                if new_password.text() != confirm_password.text():
                    QMessageBox.warning(self, "No coincide", "Las dos contraseñas nuevas no coinciden.")
                    return
                try:
                    with session_scope(factory) as session:
                        change_own_password(
                            session, account_id=account_id,
                            current_password=current_password.text(),
                            new_password=new_password.text(),
                        )
                    QMessageBox.information(self, "Contraseña cambiada", "La nueva contraseña se ha guardado.")
                except (ValueError, PermissionError) as exc:
                    QMessageBox.warning(self, "No se pudo cambiar", str(exc))
            change_password_button.clicked.connect(change_password)
            top_actions.addWidget(change_password_button)
        help_button = QPushButton("Ayuda y preguntas frecuentes")
        help_button.clicked.connect(lambda: open_workspace_tab("Ayuda", lambda: HelpDialog(self), "help"))
        logout_button = QPushButton("Cerrar sesión")
        logout_button.clicked.connect(self.request_logout)
        top_actions.addWidget(help_button)
        top_actions.addStretch(1)
        top_actions.addWidget(logout_button)
        layout.addLayout(top_actions)

        workspace = QHBoxLayout()
        workspace.setSpacing(0)
        layout.addLayout(workspace, 1)

        sidebar = QWidget()
        sidebar.setObjectName("navigationSidebar")
        sidebar.setFixedWidth(205)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(10, 14, 10, 14)
        sidebar_layout.setSpacing(6)
        sidebar_title = QLabel("MENÚ PRINCIPAL")
        sidebar_title.setObjectName("navigationTitle")
        sidebar_layout.addWidget(sidebar_title)

        tabs = QTabWidget()
        tabs.setDocumentMode(True)
        tabs.setTabsClosable(True)
        tabs.setMovable(True)
        tabs.setUsesScrollButtons(True)
        workspace_tabs = {}

        def open_workspace_tab(label: str, factory_fn, key: str | None = None) -> None:
            """Abre módulos dentro del área central, sin ventanas emergentes."""
            tab_key = key or label
            existing = workspace_tabs.get(tab_key)
            if existing is not None and tabs.indexOf(existing) >= 0:
                tabs.setCurrentWidget(existing)
                return
            widget = factory_fn()
            if isinstance(widget, QDialog):
                widget.setParent(tabs)
                widget.setWindowFlags(Qt.WindowType.Widget)
                widget.setModal(False)
            widget.setProperty("workspaceDynamic", True)
            index = tabs.addTab(widget, label)
            workspace_tabs[tab_key] = widget
            widget.setProperty("workspaceKey", tab_key)
            tabs.setCurrentIndex(index)
            widget.show()

        def close_workspace_tab(index: int) -> None:
            widget = tabs.widget(index)
            if widget is None or not widget.property("workspaceDynamic"):
                return
            key = widget.property("workspaceKey")
            if key:
                workspace_tabs.pop(key, None)
            tabs.removeTab(index)
            widget.deleteLater()

        tabs.tabCloseRequested.connect(close_workspace_tab)
        workspace.addWidget(sidebar)
        workspace.addWidget(tabs, 1)

        # Las pruebas de navegación pueden inyectar objetos centinela como
        # infraestructura; el panel solo consulta la BD con una fábrica invocable.
        if callable(factory) and account_id is not None:
            dashboard_scroll = QScrollArea()
            dashboard_scroll.setWidgetResizable(True)
            dashboard_scroll.setFrameShape(QFrame.Shape.NoFrame)
            dashboard = QWidget()
            dashboard_scroll.setWidget(dashboard)
            tabs.addTab(dashboard_scroll, "Resumen del turno")
            dashboard_layout = QVBoxLayout(dashboard)
            dashboard_layout.setContentsMargins(18, 18, 18, 18)
            dashboard_layout.setSpacing(14)
            dashboard_intro = QLabel(
                "Pendientes que requieren atención. Los contadores se calculan desde los registros actuales."
            )
            dashboard_intro.setWordWrap(True)
            dashboard_intro.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
            dashboard_layout.addWidget(dashboard_intro)
            counters = {}
            dashboard_grid = QGridLayout()
            dashboard_grid.setContentsMargins(0, 0, 0, 0)
            dashboard_grid.setHorizontalSpacing(14)
            dashboard_grid.setVerticalSpacing(14)
            dashboard_grid.setColumnStretch(0, 1)
            dashboard_grid.setColumnStretch(1, 1)
            dashboard_layout.addLayout(dashboard_grid)
            dashboard_cards = []

            def refresh_dashboard():
                now = datetime.now(timezone.utc)
                with session_scope(factory) as session:
                    active_stays = session.scalar(
                        select(func.count()).select_from(Stay).where(Stay.status == "active")
                    ) or 0
                    outside_stays = session.scalar(
                        select(func.count(func.distinct(OutingStay.stay_id)))
                        .select_from(OutingStay).join(Outing, Outing.id == OutingStay.outing_id)
                        .join(Stay, Stay.id == OutingStay.stay_id)
                        .where(Stay.status == "active", Outing.status == "in_progress")
                    ) or 0
                    counters["present"].setText(str(max(active_stays - outside_stays, 0)))
                    counters["outside"].setText(str(outside_stays))
                    counters["returns"].setText(str(session.scalar(
                        select(func.count()).select_from(Outing).where(
                            Outing.status == "in_progress", Outing.planned_return < now,
                        )
                    ) or 0))
                    relevant_entries = select(func.count()).select_from(DiaryEntry).where(
                        DiaryEntry.category.in_(("negative", "observation"))
                    )
                    counters["incidents"].setText(str(session.scalar(relevant_entries) or 0))
                    counters["tasks"].setText(str(session.scalar(
                        select(func.count()).select_from(AgendaItem).where(
                            AgendaItem.kind == "task", AgendaItem.status.in_(("pending", "in_progress")),
                            AgendaItem.starts_at < now,
                        )
                    ) or 0))
                    agenda_query = select(func.count()).select_from(AgendaItem).where(
                        AgendaItem.status.in_(("pending", "in_progress")),
                        AgendaItem.starts_at >= now,
                    )
                    if not has_health_access(session, actor_account_id=account_id):
                        agenda_query = agenda_query.where(AgendaItem.kind != "vaccine")
                    counters["agenda"].setText(str(session.scalar(agenda_query) or 0))

            def dashboard_card(row, column, key, title, description, callback):
                card = QFrame()
                card.setObjectName("dashboardCard")
                card.setMinimumWidth(0)
                card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
                card_layout = QVBoxLayout(card)
                card_layout.setContentsMargins(16, 14, 16, 14)
                card_layout.setSpacing(8)
                heading = QLabel(title)
                heading.setObjectName("dashboardCardTitle")
                value = QLabel("—")
                value.setObjectName("dashboardCardValue")
                counters[key] = value
                card_layout.addWidget(heading)
                card_layout.addWidget(value)
                detail = QLabel(description)
                detail.setObjectName("dashboardCardDescription")
                detail.setWordWrap(True)
                detail.setMinimumWidth(0)
                detail.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
                card_layout.addWidget(detail)
                action = QPushButton("Consultar")
                action.setMinimumHeight(38)
                action.clicked.connect(callback)
                card_layout.addWidget(action)
                dashboard_cards.append(card)
                dashboard_grid.addWidget(card, row, column)

            dashboard_card(0, 0, "present", "Menores presentes",
                "Estancias activas que no figuran en una salida en curso.",
                lambda: open_workspace_tab("Expedientes", lambda: ExpedientesDialog(factory, account_id), "expedientes"))
            dashboard_card(0, 1, "outside", "Menores fuera del centro",
                "Menores vinculados a salidas que todavía no constan como finalizadas.",
                lambda: open_workspace_tab("Salidas", lambda: OutingsDialog(factory, account_id), "salidas"))
            dashboard_card(1, 0, "returns", "Retornos atrasados",
                "Salidas en curso cuya hora prevista de regreso ya ha pasado.",
                lambda: open_workspace_tab("Salidas", lambda: OutingsDialog(factory, account_id), "salidas"))
            dashboard_card(1, 1, "incidents", "Incidencias abiertas",
                "Incidencias formales pendientes de cierre.",
                lambda: tabs.setCurrentWidget(diary_page))
            dashboard_card(2, 0, "tasks", "Tareas vencidas",
                "Tareas pendientes o en curso cuya fecha ya ha pasado.",
                lambda: open_workspace_tab("Agenda", lambda: AgendaDialog(factory, account_id), "agenda"))
            dashboard_card(2, 1, "agenda", "Agenda próxima",
                "Elementos pendientes o en curso con fecha futura.",
                lambda: open_workspace_tab("Agenda", lambda: AgendaDialog(factory, account_id), "agenda"))
            responsive_grid = ResponsiveDashboardGrid(dashboard, dashboard_grid, dashboard_cards)
            dashboard.setProperty("responsiveDashboardGrid", responsive_grid)
            refresh_button = QPushButton("Actualizar contadores")
            refresh_button.setMinimumHeight(40)
            refresh_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            refresh_button.clicked.connect(refresh_dashboard)
            dashboard_layout.addWidget(refresh_button, 0, Qt.AlignmentFlag.AlignLeft)
            dashboard_layout.addStretch(1)
            refresh_dashboard()

            # Actualiza los indicadores periódicamente y al volver al resumen.
            # Así los cambios realizados en otros módulos se reflejan sin pulsar
            # manualmente el botón de actualización.
            dashboard_timer = QTimer(self)
            dashboard_timer.setInterval(10_000)
            dashboard_timer.timeout.connect(refresh_dashboard)
            dashboard_timer.start()
            tabs.currentChanged.connect(
                lambda index: refresh_dashboard()
                if tabs.widget(index) is dashboard_scroll else None
            )
            self.dashboard_refresh_timer = dashboard_timer
        else:
            dashboard = QWidget()
            tabs.addTab(dashboard, "Inicio")
            dashboard_layout = QVBoxLayout(dashboard)
            dashboard_layout.addWidget(QLabel(
                "El resumen del turno y sus indicadores estarán disponibles al iniciar una sesión de trabajo."
            ))
            dashboard_layout.addStretch(1)

        def open_health_dialog():
            with session_scope(factory) as session:
                account = session.get(UserAccount, account_id)
                if account is None or not account.active or not account.professional.active:
                    QMessageBox.warning(
                        self, "Sesión no válida",
                        "La cuenta debe estar activa para consultar la ficha sanitaria.",
                    )
                    return
            open_workspace_tab("Ficha sanitaria", lambda: HealthDialog(factory, account_id), "sanitaria")

        def add_actions(tab: QWidget, actions: list[tuple[str, str, object]], columns: int = 2) -> None:
            layout = QVBoxLayout(tab)
            intro = QLabel("Accede directamente a las herramientas de trabajo. Cada apartado conserva su historial y trazabilidad.")
            intro.setObjectName("moduleIntro")
            intro.setWordWrap(True)
            layout.addWidget(intro)
            grid = QGridLayout()
            grid.setHorizontalSpacing(14)
            grid.setVerticalSpacing(14)
            layout.addLayout(grid)
            for index, (label, description, callback) in enumerate(actions):
                card = QFrame()
                card.setObjectName("moduleActionCard")
                card_layout = QVBoxLayout(card)
                card_layout.setContentsMargins(15, 13, 15, 13)
                card_layout.setSpacing(7)
                detail = QLabel(description)
                detail.setObjectName("moduleActionDescription")
                detail.setWordWrap(True)
                button = QPushButton(label)
                button.setObjectName("moduleActionButton")
                button.setMinimumHeight(38)
                button.clicked.connect(callback)
                card_layout.addWidget(button)
                card_layout.addWidget(detail, 1)
                grid.addWidget(card, index // columns, index % columns)
            grid.setRowStretch((len(actions) + columns - 1) // columns, 1)
            layout.addStretch(1)

        if factory is not None and account_id is not None:
            diary_page = QWidget()
            tabs.addTab(diary_page, "Parte diario")
            diary_layout = QVBoxLayout(diary_page)
            if callable(factory):
                diary_panel = DiaryDialog(factory, account_id)
                diary_panel.setParent(diary_page)
                diary_panel.setWindowFlags(Qt.WindowType.Widget)
                diary_layout.addWidget(diary_panel)
                diary_panel.show()
            else:
                diary_layout.addWidget(QLabel("El parte diario estará disponible al iniciar una sesión de trabajo."))

            calendar_page = QWidget()
            tabs.addTab(calendar_page, "Calendario")
            calendar_layout = QVBoxLayout(calendar_page)
            if callable(factory):
                calendar_panel = CalendarDialog(factory, account_id)
                calendar_panel.setParent(calendar_page)
                calendar_panel.setWindowFlags(Qt.WindowType.Widget)
                calendar_layout.addWidget(calendar_panel)
                calendar_panel.show()
            else:
                calendar_layout.addWidget(QLabel("El calendario estará disponible al iniciar una sesión de trabajo."))

            minor_info_page = QWidget()
            tabs.addTab(minor_info_page, "Información del menor")
            add_actions(minor_info_page, [
                ("Abrir ficha de un menor", "Consulta y actualiza los datos generales, sanitarios y documentos escaneados desde una única ficha.", lambda: open_workspace_tab("Expedientes", lambda: ExpedientesDialog(factory, account_id, documents_opener=lambda minor_id: open_workspace_tab(f"Documentos · {minor_id[:8]}", lambda: DocumentsDialog(factory, account_id, paths, minor_id=minor_id), f"documentos:{minor_id}")), "expedientes")),
            ])
        else:
            for label in ("Parte diario", "Calendario", "Información del menor"):
                placeholder = QWidget()
                tabs.addTab(placeholder, label)
                placeholder_layout = QVBoxLayout(placeholder)
                placeholder_layout.addWidget(QLabel(
                    f"{label} estará disponible al iniciar una sesión de trabajo."
                ))
                placeholder_layout.addStretch(1)

        if role is Role.ADMIN and factory is not None and account_id is not None:
            administration = QWidget()
            tabs.addTab(administration, "Administración")
            add_actions(administration, [
                ("Administrar cuentas", "Crea y administra cuentas, perfiles y estados de acceso.", lambda: open_workspace_tab("Cuentas", lambda: AccountManagementDialog(factory, account_id), "cuentas")),
                ("Copias de seguridad", "Crea, verifica y restaura copias de la base de datos.", lambda: open_workspace_tab("Copias de seguridad", lambda: BackupDialog(paths, factory, account_id), "copias")),
                ("Mantenimiento y diagnóstico", "Consulta el estado técnico y las herramientas de diagnóstico.", lambda: open_workspace_tab("Mantenimiento", lambda: MaintenanceDialog(paths, factory, account_id), "mantenimiento")),
                ("Estadísticas y memoria", "Genera consultas agregadas e informes de actividad.", lambda: open_workspace_tab("Estadísticas", lambda: ReportsDialog(factory, account_id), "estadisticas")),
            ])

        # La navegación queda a la izquierda y el área central conserva el espacio
        # para el contenido del apartado seleccionado.
        sidebar_items = [
            ("Inicio", 0),
            ("Parte diario", 1),
            ("Calendario", 2),
            ("Información del menor", 3),
        ]
        if role is Role.ADMIN and tabs.count() > 4:
            sidebar_items.append(("Administración", 4))
        for label, page_index in sidebar_items:
            nav_button = QPushButton(label)
            nav_button.setObjectName("navigationButton")
            nav_button.setCheckable(True)
            nav_button.setMinimumHeight(42)
            nav_button.clicked.connect(
                lambda checked=False, index=page_index: tabs.setCurrentIndex(index)
            )
            sidebar_layout.addWidget(nav_button)
            if page_index == 0:
                nav_button.setChecked(True)
        sidebar_layout.addStretch(1)
        sidebar_note = QLabel(f"Sesión: {display_name}")
        sidebar_note.setObjectName("navigationUser")
        sidebar_note.setWordWrap(True)
        sidebar_layout.addWidget(sidebar_note)

        def sync_navigation(index: int) -> None:
            current_label = next(
                (label for label, page_index in sidebar_items if page_index == index), ""
            )
            for button in sidebar.findChildren(QPushButton, "navigationButton"):
                button.setChecked(button.text() == current_label)

        tabs.currentChanged.connect(sync_navigation)

        notice = QLabel(
            "Núcleo técnico en desarrollo. Todavía no está habilitado para introducir datos reales "
            "de menores ni para uso asistencial."
        )
        notice.setWordWrap(True)
        notice.setStyleSheet("padding: 12px;")
        layout.addWidget(notice)
        self.setCentralWidget(page)

    def request_logout(self) -> None:
        self.logout_requested = True
        self.close()

def main() -> int:
    demo_mode = "--demo" in sys.argv
    qt_args = [arg for arg in sys.argv if arg != "--demo"]
    app = QApplication(qt_args)
    app.setApplicationName("Gestión del Centro")
    app.setFont(QFont("Segoe UI", 10))
    app.setStyleSheet("""
        QWidget {
            color: #243247;
            font-family: "Segoe UI";
            font-size: 11pt;
        }
        QMainWindow, QDialog, QWidget#centralwidget {
            background: #F4F7FB;
        }
        QDialog {
            background: #F7F9FC;
        }
        QLabel {
            background: transparent;
        }
        QWidget#navigationSidebar {
            background: #EAF0F6;
            border-right: 1px solid #DCE4EE;
        }
        QLabel#navigationTitle {
            color: #6A7D91;
            font-size: 8pt;
            font-weight: 700;
            padding: 2px 8px 10px 8px;
        }
        QPushButton#navigationButton {
            background: transparent;
            color: #425A70;
            border: 0;
            border-radius: 7px;
            text-align: left;
            padding: 9px 12px;
            font-weight: 600;
        }
        QPushButton#navigationButton:hover {
            background: #DCE7F0;
        }
        QPushButton#navigationButton:checked {
            background: #FFFFFF;
            color: #175C8E;
            border: 1px solid #D4E2EE;
        }
        QLabel#navigationUser {
            color: #65768A;
            font-size: 10pt;
            padding: 8px;
        }
        QFrame#dashboardCard {
            background: #FFFFFF;
            border: 1px solid #DCE4EE;
            border-radius: 10px;
        }
        QLabel#dashboardCardTitle {
            color: #385B78;
            font-size: 11pt;
            font-weight: 600;
        }
        QLabel#dashboardCardValue {
            color: #175C8E;
            font-size: 30pt;
            font-weight: 700;
            padding: 1px 0;
        }
        QLabel#dashboardCardDescription {
            color: #65768A;
            font-size: 9pt;
        }
        QLabel#moduleIntro {
            color: #65768A;
            font-size: 10pt;
            padding: 4px 2px 8px 2px;
        }
        QFrame#moduleActionCard {
            background: #FFFFFF;
            border: 1px solid #DCE4EE;
            border-radius: 10px;
        }
        QLabel#moduleActionTitle {
            color: #294E6B;
            font-size: 11pt;
            font-weight: 600;
        }
        QLabel#moduleActionDescription {
            color: #65768A;
            font-size: 10pt;
        }
        QPushButton#moduleActionButton {
            background: #EAF2F8;
            color: #175C8E;
            border-color: #D4E2EE;
            text-align: left;
        }
        QPushButton#moduleActionButton:hover {
            background: #DCEAF5;
            border-color: #AFC9DD;
        }
        QTabWidget::pane {
            border: 1px solid #DCE4EE;
            border-radius: 8px;
            background: #FFFFFF;
            top: -1px;
        }
        QTabBar::tab {
            background: #EAF0F6;
            color: #53657B;
            border: 1px solid #DCE4EE;
            padding: 9px 16px;
            margin-right: 3px;
            border-top-left-radius: 7px;
            border-top-right-radius: 7px;
        }
        QTabBar::tab:selected {
            background: #FFFFFF;
            color: #175C8E;
            border-bottom-color: #FFFFFF;
            font-weight: 600;
        }
        QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QDateEdit,
        QDateTimeEdit, QSpinBox, QDoubleSpinBox {
            background: #FFFFFF;
            border: 1px solid #CBD6E2;
            border-radius: 6px;
            padding: 7px 9px;
            selection-background-color: #B8D8F0;
        }
        QLineEdit:focus, QTextEdit:focus, QComboBox:focus, QDateEdit:focus,
        QDateTimeEdit:focus {
            border: 1px solid #3985B8;
        }
        QComboBox::drop-down {
            border: 0;
            width: 25px;
        }
        QPushButton {
            background: #E8F0F7;
            color: #234E70;
            border: 1px solid #D2DFEA;
            border-radius: 6px;
            padding: 8px 13px;
            min-height: 18px;
            font-weight: 600;
        }
        QPushButton:hover {
            background: #DCEAF5;
            border-color: #AFC9DD;
        }
        QPushButton:pressed {
            background: #C9DFEF;
        }
        QPushButton:disabled {
            background: #EEF1F4;
            color: #98A4B1;
        }
        QTableWidget, QTableView, QTreeWidget, QListWidget {
            background: #FFFFFF;
            alternate-background-color: #F6F9FC;
            border: 1px solid #DCE4EE;
            border-radius: 7px;
            gridline-color: #E9EEF4;
            selection-background-color: #DCECF8;
            selection-color: #183B56;
        }
        QHeaderView::section {
            background: #EDF2F7;
            color: #42566D;
            border: 0;
            border-bottom: 1px solid #DCE4EE;
            padding: 9px 7px;
            font-weight: 600;
        }
        QTableWidget::item {
            padding: 5px;
            border-bottom: 1px solid #EEF2F6;
        }
        QGroupBox {
            background: #FFFFFF;
            border: 1px solid #DCE4EE;
            border-radius: 8px;
            margin-top: 12px;
            padding: 12px;
            font-weight: 600;
        }
        QGroupBox::title {
            subcontrol-origin: margin;
            left: 12px;
            padding: 0 5px;
            color: #385B78;
        }
        QScrollBar:vertical {
            background: #F1F4F8;
            width: 11px;
            margin: 2px;
        }
        QScrollBar::handle:vertical {
            background: #C5D1DD;
            min-height: 24px;
            border-radius: 5px;
        }
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
            height: 0;
        }
        QToolTip {
            background: #26384A;
            color: #FFFFFF;
            border: 0;
            padding: 5px 7px;
        }
    """)
    if demo_mode:
        demo_root = (Path(sys.executable).resolve().parent / "demo_data"
                     if getattr(sys, "frozen", False)
                     else Path(__file__).resolve().parents[2] / ".centro_demo")
        paths = data_paths(demo_root)
    else:
        paths = data_paths()
    ensure_data_directories(paths)
    instance_lock = QLockFile(str(paths.root / ".gestion_centro.lock"))
    instance_lock.setStaleLockTime(0)
    if not instance_lock.tryLock(100):
        QMessageBox.warning(None, "Aplicación ya abierta", "Ya hay otra instancia de Gestión del Centro utilizando esta carpeta de datos.")
        return 1
    try:
        recovered = recover_interrupted_restore(paths)
        cleanup_backup_workdirs(paths)
        if recovered:
            QMessageBox.information(None, "Recuperación completada",
                "Se ha recuperado la copia previa a una restauración interrumpida.")
    except Exception as exc:
        QMessageBox.critical(None, "Recuperación pendiente",
            f"No se puede iniciar de forma segura. Conserva las copias y solicita asistencia técnica.\n{exc}")
        instance_lock.unlock()
        return 1
    engine = build_engine(paths.database)
    try:
        upgrade_database_with_backup(engine, paths)
    except Exception as exc:
        QMessageBox.critical(None, "Error de base de datos", f"No se pudo preparar la base de datos de forma segura:\n{exc}")
        engine.dispose()
        instance_lock.unlock()
        return 1
    factory = build_session_factory(engine)

    if demo_mode:
        try:
            seed_demo_data(factory)
        except Exception as exc:
            QMessageBox.critical(None, "Error al preparar la demostración", f"No se pudieron crear los datos ficticios de demostración:\n{exc}")
            engine.dispose()
            instance_lock.unlock()
            return 1

    # Keep daily backups serialized with GUI writes; never run during a modal dialog.
    last_backup_day = None

    def check_daily_backup():
        nonlocal last_backup_day
        now = datetime.now(timezone.utc)
        day = now.date()
        if last_backup_day == day or restoration_pending(paths):
            return
        ensure_daily_backup(paths, now=now)
        last_backup_day = day

    try:
        check_daily_backup()
    except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile, RuntimeError) as exc:
        QMessageBox.warning(None, "Copia diaria no creada",
            f"No se pudo completar la copia diaria. Se reintentará durante el uso.\n{exc}")

    # El autocierre se ejecuta en una transacción propia al arrancar para que
    # permanezca guardado aunque después se rechace una anotación tardía.
    with session_scope(factory) as session:
        close_expired_diary_days(session)
        first_admin = session.scalar(select(func.count()).select_from(UserAccount)) == 0

    result_code = 0
    while True:
        authenticated = None
        login_failures = 0
        while authenticated is None:
            with session_scope(factory) as session:
                active_accounts = session.scalars(
                    select(UserAccount).where(UserAccount.active.is_(True))
                ).all()
                available_accounts = sorted(
                    [(account.professional.display_name, account.username)
                     for account in active_accounts if account.professional],
                    key=lambda item: item[0].casefold(),
                )
            dialog = CredentialsDialog(
                first_admin=first_admin, available_accounts=available_accounts
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                engine.dispose()
                instance_lock.unlock()
                return 0
            name, username, password = dialog.values()
            try:
                with session_scope(factory) as session:
                    if first_admin:
                        create_professional_account(
                            session, display_name=name, username=username,
                            password=password, role=Role.ADMIN,
                        )
                        first_admin = False
                    auth_result = authenticate(session, username=username, password=password)
                if auth_result.status is AuthStatus.SUCCESS:
                    authenticated = auth_result
                else:
                    login_failures += 1
                if auth_result.status is AuthStatus.RETRY_FLOW_CLOSED or login_failures >= 5:
                    QMessageBox.warning(None, "Acceso cerrado", "Cinco intentos fallidos. El proceso de acceso se cerrará.")
                    engine.dispose()
                    instance_lock.unlock()
                    return 1
                elif auth_result.status is not AuthStatus.SUCCESS:
                    QMessageBox.warning(None, "Acceso no válido", "Usuario o contraseña incorrectos, o cuenta inactiva.")
            except ValueError as exc:
                QMessageBox.warning(None, "No se pudo crear la cuenta", str(exc))

        with session_scope(factory) as session:
            account = session.get(UserAccount, authenticated.account_id)
            display_name = account.professional.display_name if account else "Profesional"
            username = account.username if account else ""
            role = authenticated.role or Role.EDUCATOR
        window = MainWindow(display_name, role, factory, authenticated.account_id, paths)
        if demo_mode:
            window.setWindowTitle("Gestión del Centro · DEMOSTRACIÓN · datos separados")

        monitor = None
        def lock_session() -> None:
            nonlocal monitor
            window.hide()
            QMessageBox.information(None, "Sesión bloqueada", "La sesión se ha bloqueado por 15 minutos de inactividad. Introduce de nuevo tu contraseña para continuar.")
            failures = 0
            while True:
                lock_dialog = CredentialsDialog(fixed_username=username)
                if lock_dialog.exec() != QDialog.DialogCode.Accepted:
                    app.quit()
                    return
                _, _, lock_password = lock_dialog.values()
                with session_scope(factory) as session:
                    lock_result = authenticate(session, username=username, password=lock_password)
                if lock_result.status is AuthStatus.SUCCESS and lock_result.account_id == authenticated.account_id:
                    window.show()
                    monitor.resume()
                    return
                failures += 1
                if failures >= 5 or lock_result.status is AuthStatus.RETRY_FLOW_CLOSED:
                    QMessageBox.warning(None, "Acceso cerrado", "Se ha cerrado la sesión tras cinco intentos fallidos.")
                    app.quit()
                    return
                QMessageBox.warning(None, "Contraseña incorrecta", "La contraseña no es válida. La sesión continúa bloqueada.")

        monitor = IdleMonitor(app, lock_session)
        backup_timer = QTimer(window)
        backup_timer.setInterval(15 * 60 * 1000)

        def periodic_backup():
            if QApplication.activeModalWidget() is not None or not window.isVisible():
                return
            try:
                check_daily_backup()
            except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile, RuntimeError):
                window.statusBar().showMessage(
                    "Copia diaria pendiente. Comprueba el espacio y los permisos.", 60000)

        backup_timer.timeout.connect(periodic_backup)
        backup_timer.start()
        window.show()
        result_code = app.exec()
        backup_timer.stop()
        monitor.stop()
        if restoration_pending(paths):
            break
        with session_scope(factory) as session:
            session.add(AccessAudit(
                account_id=authenticated.account_id, username_snapshot=username, event="logout"
            ))
        if not window.logout_requested:
            break

    engine.dispose()
    instance_lock.unlock()
    return result_code