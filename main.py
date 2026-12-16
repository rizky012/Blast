import csv
import hashlib
import hmac
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import qrcode
import requests
from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QImageReader, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QInputDialog, QLineEdit, QMainWindow, QMessageBox, QPushButton,
    QPlainTextEdit, QProgressBar, QScrollArea, QSpinBox, QStackedWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget
)

ROOT = Path(__file__).resolve().parent
APPDATA = Path(os.getenv("APPDATA", str(ROOT)))
DATA = APPDATA / "LuanyiBlast_Rebuild"
DB_PATH = DATA / "luanyi_blast.sqlite3"
SERVICE_PATH = ROOT / "baileys_service.js"
BAILEYS_URL = "http://127.0.0.1:8766"
LOG_PATH = DATA / "baileys_service.log"
LOGO_PATH = ROOT / "logo.webp"
PASSWORD_ITERATIONS = 310_000
MIN_WITHDRAWAL = 15_000

DATA.mkdir(parents=True, exist_ok=True)


@contextmanager
def open_db():
    connection = sqlite3.connect(DB_PATH, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=15000")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def generate_referral_code(connection):
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _attempt in range(20):
        code = "".join(secrets.choice(alphabet) for _ in range(6))
        exists = connection.execute(
            "SELECT 1 FROM users WHERE referral_code=?",
            (code,)
        ).fetchone()
        if not exists:
            return code
    raise RuntimeError("Tidak dapat membuat kode referral unik.")


def get_app_setting(key, default=""):
    with open_db() as connection:
        row = connection.execute(
            "SELECT value FROM app_settings WHERE key=?", (key,)
        ).fetchone()
    return row["value"] if row else default


def set_app_setting(key, value):
    with open_db() as connection:
        connection.execute(
            """
            INSERT INTO app_settings(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, str(value))
        )


def initialize_db():
    with open_db() as connection:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS contact_databases (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                template_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS contacts (
                id INTEGER PRIMARY KEY,
                database_id INTEGER NOT NULL,
                phone TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                UNIQUE(database_id, phone)
            );
            CREATE TABLE IF NOT EXISTS templates (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                body TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sends (
                id INTEGER PRIMARY KEY,
                phone TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                account_id INTEGER NOT NULL,
                sender_phone TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                message_id TEXT,
                delivery_status TEXT NOT NULL DEFAULT 'UNTRACKED',
                delivery_detail TEXT NOT NULL DEFAULT '',
                delivery_updated_at TEXT,
                database_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                password_salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('owner', 'worker')),
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                full_name TEXT NOT NULL DEFAULT '',
                referral_code TEXT NOT NULL DEFAULT '',
                payout_type TEXT NOT NULL DEFAULT '',
                payout_provider TEXT NOT NULL DEFAULT '',
                payout_account TEXT NOT NULL DEFAULT '',
                payout_name TEXT NOT NULL DEFAULT '',
                terms_accepted_at TEXT,
                profile_acknowledged_at TEXT
            );
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS worker_earnings (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                send_id INTEGER NOT NULL UNIQUE,
                amount INTEGER NOT NULL CHECK(amount > 0),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS affiliate_earnings (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                referred_worker_id INTEGER NOT NULL,
                send_id INTEGER NOT NULL UNIQUE,
                amount INTEGER NOT NULL CHECK(amount > 0),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS worker_accounts (
                user_id INTEGER NOT NULL,
                account_id INTEGER NOT NULL UNIQUE,
                PRIMARY KEY(user_id, account_id)
            );
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                status TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK(status IN ('PENDING', 'PAID', 'REJECTED')),
                requested_at TEXT NOT NULL,
                processed_at TEXT,
                note TEXT NOT NULL DEFAULT ''
            );
        """)
        user_columns = {
            row["name"] for row in
            connection.execute("PRAGMA table_info(users)").fetchall()
        }
        user_additions = {
            "full_name": "TEXT NOT NULL DEFAULT ''",
            "referral_code": "TEXT NOT NULL DEFAULT ''",
            "referred_by_user_id": "INTEGER",
            "payout_type": "TEXT NOT NULL DEFAULT ''",
            "payout_provider": "TEXT NOT NULL DEFAULT ''",
            "payout_account": "TEXT NOT NULL DEFAULT ''",
            "payout_name": "TEXT NOT NULL DEFAULT ''",
            "terms_accepted_at": "TEXT",
            "profile_acknowledged_at": "TEXT"
        }
        for column, definition in user_additions.items():
            if column not in user_columns:
                connection.execute(
                    f"ALTER TABLE users ADD COLUMN {column} {definition}"
                )
        seen_referral_codes = set()
        workers = connection.execute(
            """
            SELECT id, referral_code FROM users
            WHERE role='worker' ORDER BY id
            """
        ).fetchall()
        for user in workers:
            code = (user["referral_code"] or "").strip().upper()
            if (
                not re.fullmatch(r"[A-HJ-NP-Z2-9]{6}", code)
                or code in seen_referral_codes
            ):
                code = generate_referral_code(connection)
                connection.execute(
                    "UPDATE users SET referral_code=? WHERE id=?",
                    (code, user["id"])
                )
            elif code != user["referral_code"]:
                connection.execute(
                    "UPDATE users SET referral_code=? WHERE id=?",
                    (code, user["id"])
                )
            seen_referral_codes.add(code)
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_referral_code "
            "ON users(referral_code) WHERE referral_code != ''"
        )
        connection.execute(
            "INSERT OR IGNORE INTO app_settings(key, value) "
            "VALUES ('worker_rate_per_message', '0')"
        )
        connection.execute(
            "INSERT OR IGNORE INTO app_settings(key, value) "
            "VALUES ('affiliate_rate_per_message', '0')"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_worker_earnings_user "
            "ON worker_earnings(user_id, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_affiliate_earnings_user "
            "ON affiliate_earnings(user_id, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_worker_accounts_user "
            "ON worker_accounts(user_id, account_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_withdrawals_user_status "
            "ON withdrawals(user_id, status)"
        )
        contact_columns = {
            row["name"] for row in
            connection.execute("PRAGMA table_info(contacts)").fetchall()
        }
        legacy_database_id = None
        if "database_id" not in contact_columns:
            connection.execute(
                "INSERT OR IGNORE INTO contact_databases(name) VALUES (?)",
                ("Belum dikelompokkan",)
            )
            legacy_database_id = connection.execute(
                "SELECT id FROM contact_databases WHERE name=?",
                ("Belum dikelompokkan",)
            ).fetchone()["id"]
            connection.execute("""
                CREATE TABLE contacts_migrated (
                    id INTEGER PRIMARY KEY,
                    database_id INTEGER NOT NULL,
                    phone TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    UNIQUE(database_id, phone)
                )
            """)
            connection.execute(
                """
                INSERT INTO contacts_migrated(id, database_id, phone, name)
                SELECT id, ?, phone, name FROM contacts
                """,
                (legacy_database_id,)
            )
            connection.execute("DROP TABLE contacts")
            connection.execute(
                "ALTER TABLE contacts_migrated RENAME TO contacts"
            )

        columns = {
            row["name"] for row in
            connection.execute("PRAGMA table_info(sends)").fetchall()
        }
        additions = {
            "sender_phone": "TEXT NOT NULL DEFAULT ''",
            "message_id": "TEXT",
            "delivery_status": "TEXT NOT NULL DEFAULT 'UNTRACKED'",
            "delivery_detail": "TEXT NOT NULL DEFAULT ''",
            "delivery_updated_at": "TEXT",
            "database_id": "INTEGER",
            "user_id": "INTEGER"
        }
        for column, definition in additions.items():
            if column not in columns:
                connection.execute(
                    f"ALTER TABLE sends ADD COLUMN {column} {definition}"
                )
        if legacy_database_id is not None:
            connection.execute(
                "UPDATE sends SET database_id=? WHERE database_id IS NULL",
                (legacy_database_id,)
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_contacts_database "
            "ON contacts(database_id, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_sends_database_phone "
            "ON sends(database_id, phone)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_sends_user_id ON sends(user_id)"
        )
        connection.execute(
            """
            UPDATE sends
            SET delivery_status='SUCCESS',
                delivery_detail='Pesan diterima oleh WhatsApp; menunggu detail receipt.'
            WHERE delivery_status='PENDING'
              AND status='TERKIRIM'
              AND message_id IS NOT NULL
            """
        )
        connection.execute(
            """
            UPDATE sends
            SET delivery_status = CASE
                WHEN status = 'TERKIRIM' THEN 'UNTRACKED'
                WHEN status IN ('GAGAL', 'GAGAL SIMPAN RIWAYAT') THEN 'FAILED'
                WHEN status = 'PERLU_DICEK' THEN 'PERLU_DICEK'
                ELSE delivery_status
            END
            WHERE message_id IS NULL
            """
        )
        connection.execute(
            """
            UPDATE sends
            SET delivery_status = CASE
                    WHEN status='TERKIRIM' AND message_id IS NOT NULL
                        THEN 'SUCCESS'
                    ELSE 'PERLU_DICEK'
                END,
                delivery_detail='Tidak ada receipt WhatsApp; pesan tidak otomatis dianggap gagal.'
            WHERE delivery_status='NO_ACK'
               OR (
                    delivery_status='FAILED'
                    AND delivery_detail='Tidak ada tanda centang dalam 10 detik.'
               )
            """
        )


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    password_hash = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS
    )
    return salt.hex(), password_hash.hex()


def verify_password(password, salt_hex, expected_hash):
    try:
        salt = bytes.fromhex(salt_hex)
        candidate = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS
        ).hex()
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(candidate, expected_hash)


def create_user(username, password, role, profile=None):
    username = username.strip().lower()
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{3,32}", username):
        raise ValueError(
            "Username harus 3–32 karakter: huruf, angka, titik, garis bawah, atau tanda hubung."
        )
    if len(password) < 8:
        raise ValueError("Kata sandi harus minimal 8 karakter.")
    if role not in ("owner", "worker"):
        raise ValueError("Peran akun tidak valid.")

    salt, password_hash = hash_password(password)
    profile = profile or {}
    with open_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if role == "owner":
            if connection.execute(
                "SELECT EXISTS(SELECT 1 FROM users)"
            ).fetchone()[0]:
                raise ValueError("Akun owner sudah pernah dibuat.")
        invited_by = None
        invitation_code = profile.get("invitation_code", "").strip().upper()
        if invitation_code:
            inviter = connection.execute(
                """
                SELECT id FROM users
                WHERE role='worker' AND active=1 AND referral_code=?
                """,
                (invitation_code,)
            ).fetchone()
            if not inviter:
                raise ValueError("Kode undangan tidak ditemukan atau tidak aktif.")
            invited_by = inviter["id"]
        referral_code = (
            generate_referral_code(connection) if role == "worker" else ""
        )
        cursor = connection.execute(
            """
            INSERT INTO users
                (username, password_salt, password_hash, role, created_at,
                 full_name, referral_code, referred_by_user_id, payout_type,
                 payout_provider, payout_account, payout_name, terms_accepted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                username, salt, password_hash, role,
                datetime.now().isoformat(timespec="seconds"),
                profile.get("full_name", "").strip(),
                referral_code, invited_by,
                profile.get("payout_type", ""),
                profile.get("payout_provider", ""),
                profile.get("payout_account", "").strip(),
                profile.get("payout_name", "").strip(),
                datetime.now().isoformat(timespec="seconds")
                if profile.get("terms_accepted") else None
            )
        )
        row = connection.execute(
            "SELECT id, username, role, referral_code FROM users WHERE id=?",
            (cursor.lastrowid,)
        ).fetchone()
        return dict(row)


def authenticate_user(username, password):
    with open_db() as connection:
        user = connection.execute(
            """
            SELECT id, username, password_salt, password_hash, role
            FROM users
            WHERE username=? AND active=1
            """,
            (username.strip(),)
        ).fetchone()
    if not user or not verify_password(
        password, user["password_salt"], user["password_hash"]
    ):
        return None
    return {
        "id": user["id"],
        "username": user["username"],
        "role": user["role"]
    }


def worker_balance(connection, user_id):
    earned = connection.execute(
        """
        SELECT COALESCE((SELECT SUM(amount) FROM worker_earnings WHERE user_id=?), 0)
             + COALESCE((SELECT SUM(amount) FROM affiliate_earnings WHERE user_id=?), 0)
        """,
        (user_id, user_id)
    ).fetchone()[0]
    reserved = connection.execute(
        """
        SELECT COALESCE(SUM(amount), 0) FROM withdrawals
        WHERE user_id=? AND status IN ('PENDING', 'PAID')
        """,
        (user_id,)
    ).fetchone()[0]
    return earned - reserved


def visible_account_ids(user):
    if user["role"] == "owner":
        return None
    with open_db() as connection:
        rows = connection.execute(
            "SELECT account_id FROM worker_accounts WHERE user_id=?",
            (user["id"],)
        ).fetchall()
    return {row["account_id"] for row in rows}


def request_withdrawal(user_id, amount):
    if type(amount) is not int or amount < MIN_WITHDRAWAL:
        raise ValueError(
            f"Minimal withdraw Rp{MIN_WITHDRAWAL:,}."
        )
    with open_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        user = connection.execute(
            "SELECT role, active FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if not user or user["role"] != "worker" or not user["active"]:
            raise ValueError("Akun worker tidak aktif.")
        balance = worker_balance(connection, user_id)
        if amount > balance:
            raise ValueError("Saldo tersedia tidak mencukupi.")
        connection.execute(
            """
            INSERT INTO withdrawals(user_id, amount, requested_at)
            VALUES (?, ?, ?)
            """,
            (user_id, amount, datetime.now().isoformat(timespec="seconds"))
        )


def set_worker_rate(amount):
    if type(amount) is not int or amount < 0:
        raise ValueError("Tarif harus berupa angka rupiah nol atau lebih.")
    with open_db() as connection:
        connection.execute(
            """
            INSERT INTO app_settings(key, value)
            VALUES ('worker_rate_per_message', ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (str(amount),)
        )


def set_affiliate_rate(amount):
    if type(amount) is not int or amount < 0:
        raise ValueError("Bonus referral harus berupa angka rupiah nol atau lebih.")
    set_app_setting("affiliate_rate_per_message", amount)


def process_withdrawal(withdrawal_id, status, note=""):
    if status not in ("PAID", "REJECTED"):
        raise ValueError("Status withdraw tidak valid.")
    with open_db() as connection:
        cursor = connection.execute(
            """
            UPDATE withdrawals
            SET status=?, processed_at=?, note=?
            WHERE id=? AND status='PENDING'
            """,
            (
                status, datetime.now().isoformat(timespec="seconds"),
                note.strip(), withdrawal_id
            )
        )
        if cursor.rowcount != 1:
            raise ValueError("Pengajuan sudah diproses atau tidak ditemukan.")


class LoginDialog(QDialog):
    def __init__(self):
        super().__init__()
        self.user = None
        with open_db() as connection:
            has_users = connection.execute(
                "SELECT EXISTS(SELECT 1 FROM users)"
            ).fetchone()[0]

        self.first_setup = not has_users
        self.setWindowTitle(
            "Buat akun owner" if self.first_setup else "Login Luanyi Blast"
        )
        self.setMinimumWidth(360)
        layout = QVBoxLayout(self)
        title = QLabel(
            "Siapkan akun owner pertama"
            if self.first_setup else "Masuk ke Luanyi Blast"
        )
        title.setStyleSheet("font-size:16pt;font-weight:700")
        layout.addWidget(title)

        form = QFormLayout()
        self.username = QLineEdit()
        if self.first_setup:
            self.username.setText("Rini04")
            self.username.setReadOnly(True)
        self.username.setPlaceholderText("Username")
        form.addRow("Username", self.username)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.password.setPlaceholderText("Minimal 8 karakter")
        form.addRow("Kata sandi", self.password)
        if self.first_setup:
            self.confirm_password = QLineEdit()
            self.confirm_password.setEchoMode(QLineEdit.Password)
            form.addRow("Ulangi kata sandi", self.confirm_password)
        layout.addLayout(form)

        self.error_label = QLabel()
        self.error_label.setStyleSheet("color:#b42318")
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)
        submit = QPushButton(
            "Buat akun owner" if self.first_setup else "Masuk"
        )
        submit.setObjectName("primaryButton")
        submit.clicked.connect(self.submit)
        self.password.returnPressed.connect(self.submit)
        layout.addWidget(submit)
        if not self.first_setup:
            register = QPushButton("Belum punya akun? Daftar worker")
            register.clicked.connect(self.register_worker)
            layout.addWidget(register)

    def submit(self):
        username = self.username.text().strip()
        password = self.password.text()
        if self.first_setup:
            if password != self.confirm_password.text():
                self.error_label.setText("Kata sandi tidak sama.")
                return
            try:
                self.user = create_user(username, password, "owner")
            except (ValueError, sqlite3.IntegrityError) as error:
                self.error_label.setText(str(error))
                return
        else:
            self.user = authenticate_user(username, password)
            if self.user is None:
                self.error_label.setText(
                    "Username atau kata sandi salah, atau akun dinonaktifkan."
                )
                self.password.clear()
                return
        self.accept()

    def register_worker(self):
        dialog = WorkerRegistrationDialog(self)
        if dialog.exec() == QDialog.Accepted:
            self.user = authenticate_user(
                dialog.user["username"], dialog.password_value
            )
            if self.user is None:
                self.error_label.setText(
                    "Akun dibuat, tetapi login otomatis gagal. Silakan masuk."
                )
                return
            self.accept()


class WorkerRegistrationDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.user = None
        self.password_value = ""
        self.setWindowTitle("Pendaftaran worker Luanyi Blast")
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        self.title = QLabel("Buat Akun Worker")
        self.title.setStyleSheet("font-size:16pt;font-weight:700")
        self.title.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.title)
        self.subtitle = QLabel("Daftar untuk mulai bekerja")
        self.subtitle.setObjectName("muted")
        self.subtitle.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.subtitle)
        self.progress = QLabel()
        self.progress.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.progress)
        self.steps = QStackedWidget()
        layout.addWidget(self.steps)

        name_page = QWidget()
        name_form = QFormLayout(name_page)
        self.full_name = QLineEdit()
        self.full_name.setPlaceholderText("Contoh: Rini Aprilia")
        name_form.addRow("Nama lengkap", self.full_name)
        name_form.addRow("", QLabel("Gunakan nama sesuai identitas Anda."))
        self.steps.addWidget(name_page)

        account_page = QWidget()
        account_form = QFormLayout(account_page)
        self.username = QLineEdit()
        self.username.setPlaceholderText("3–32 karakter")
        account_form.addRow("Nama pengguna", self.username)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.password.setPlaceholderText("Minimal 8 karakter")
        account_form.addRow("Kata sandi", self.password)
        self.confirm_password = QLineEdit()
        self.confirm_password.setEchoMode(QLineEdit.Password)
        account_form.addRow("Ulangi kata sandi", self.confirm_password)
        self.show_password = QCheckBox("Tampilkan kata sandi")
        self.show_password.toggled.connect(self.toggle_password_visibility)
        account_form.addRow("", self.show_password)
        self.steps.addWidget(account_page)

        payout_page = QWidget()
        payout_form = QFormLayout(payout_page)
        self.invitation_code = QLineEdit()
        self.invitation_code.setPlaceholderText("Opsional")
        payout_form.addRow("Kode undangan (opsional)", self.invitation_code)
        self.payout_type = QComboBox()
        self.payout_type.addItems(["E-Wallet", "Bank"])
        self.payout_provider = QComboBox()
        self.payout_type.currentTextChanged.connect(
            self.update_payout_providers
        )
        payout_form.addRow("Jenis pencairan", self.payout_type)
        payout_form.addRow("Penyedia", self.payout_provider)
        self.payout_account = QLineEdit()
        self.payout_account.setPlaceholderText("Nomor rekening / nomor HP")
        payout_form.addRow("Nomor tujuan", self.payout_account)
        self.payout_name = QLineEdit()
        self.payout_name.setPlaceholderText("Nama sesuai rekening")
        payout_form.addRow("Nama pemilik", self.payout_name)
        payout_form.addRow("", QLabel(
            "Pastikan data pencairan benar sebelum melanjutkan."
        ))
        self.steps.addWidget(payout_page)

        terms_page = QWidget()
        terms_layout = QVBoxLayout(terms_page)
        terms_heading = QLabel("Verifikasi & Persetujuan")
        terms_heading.setObjectName("sectionTitle")
        terms_heading.setAlignment(Qt.AlignCenter)
        terms_layout.addWidget(terms_heading)
        notice = QLabel(
            "Pastikan nama pengguna dan data pencairan sudah benar. "
            "Aplikasi desktop ini menyimpan akun secara lokal pada komputer "
            "tempat aplikasi dijalankan. Amankan perangkat dan folder data."
        )
        notice.setWordWrap(True)
        terms_layout.addWidget(notice)
        self.terms_check = QCheckBox(
            "Saya menyetujui syarat penggunaan dan kebijakan privasi."
        )
        terms_layout.addWidget(self.terms_check)
        self.local_check = QCheckBox("Saya bukan robot (verifikasi lokal)")
        terms_layout.addWidget(self.local_check)
        terms_layout.addStretch()
        self.steps.addWidget(terms_page)

        self.error_label = QLabel()
        self.error_label.setStyleSheet("color:#b42318")
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)
        buttons = QHBoxLayout()
        self.back_button = QPushButton("‹  Kembali")
        self.back_button.clicked.connect(self.back)
        buttons.addWidget(self.back_button)
        buttons.addStretch()
        self.next_button = QPushButton("Lanjut  ›")
        self.next_button.setObjectName("primaryButton")
        self.next_button.clicked.connect(self.next)
        buttons.addWidget(self.next_button)
        layout.addLayout(buttons)
        login_link = QPushButton("Sudah punya akun? Masuk")
        login_link.clicked.connect(self.reject)
        layout.addWidget(login_link)
        self.update_payout_providers()
        self.update_step()

    def toggle_password_visibility(self, visible):
        mode = QLineEdit.Normal if visible else QLineEdit.Password
        self.password.setEchoMode(mode)
        self.confirm_password.setEchoMode(mode)

    def update_payout_providers(self):
        is_bank = self.payout_type.currentText() == "Bank"
        providers = (
            ["BCA", "BRI", "BNI", "Mandiri", "BSI", "Bank lainnya"]
            if is_bank else ["DANA", "OVO", "GoPay", "ShopeePay", "LinkAja"]
        )
        selected = self.payout_provider.currentText()
        self.payout_provider.clear()
        self.payout_provider.addItems(providers)
        if selected in providers:
            self.payout_provider.setCurrentText(selected)

    def update_step(self):
        step = self.steps.currentIndex()
        self.progress.setText(
            "   ".join(
                f"● {index + 1}" if index <= step else f"○ {index + 1}"
                for index in range(self.steps.count())
            )
        )
        self.back_button.setEnabled(step > 0)
        last_step = step == self.steps.count() - 1
        self.next_button.setText("Selesaikan" if last_step else "Lanjut  ›")
        self.title.setText("Buat Akun Worker")
        self.subtitle.setText(
            ["Mulai dengan nama lengkap", "Buat detail akun",
             "Atur tujuan pencairan", "Tinjau dan setujui"][step]
        )
        self.error_label.clear()

    def validate_step(self):
        step = self.steps.currentIndex()
        if step == 0 and not self.full_name.text().strip():
            return "Masukkan nama lengkap."
        if step == 1:
            username = self.username.text().strip()
            if not re.fullmatch(r"[a-zA-Z0-9_.-]{3,32}", username):
                return "Username harus 3–32 karakter (huruf, angka, titik, _ atau -)."
            if len(self.password.text()) < 8:
                return "Kata sandi harus minimal 8 karakter."
            if self.password.text() != self.confirm_password.text():
                return "Konfirmasi kata sandi tidak sama."
        if step == 2:
            if not self.payout_account.text().strip():
                return "Masukkan nomor rekening atau nomor HP pencairan."
            if not self.payout_name.text().strip():
                return "Masukkan nama pemilik rekening atau e-wallet."
        if step == 3:
            if not self.terms_check.isChecked():
                return "Setujui syarat penggunaan untuk melanjutkan."
            if not self.local_check.isChecked():
                return "Selesaikan verifikasi lokal untuk melanjutkan."
        return ""

    def back(self):
        if self.steps.currentIndex() > 0:
            self.steps.setCurrentIndex(self.steps.currentIndex() - 1)
            self.update_step()

    def next(self):
        error = self.validate_step()
        if error:
            self.error_label.setText(error)
            return
        if self.steps.currentIndex() < self.steps.count() - 1:
            self.steps.setCurrentIndex(self.steps.currentIndex() + 1)
            self.update_step()
            return
        profile = {
            "full_name": self.full_name.text(),
            "invitation_code": self.invitation_code.text(),
            "payout_type": self.payout_type.currentText(),
            "payout_provider": self.payout_provider.currentText(),
            "payout_account": self.payout_account.text(),
            "payout_name": self.payout_name.text(),
            "terms_accepted": True
        }
        try:
            created = create_user(
                self.username.text(), self.password.text(), "worker", profile
            )
        except (ValueError, sqlite3.IntegrityError) as error:
            self.error_label.setText(str(error))
            return
        self.password_value = self.password.text()
        self.user = created
        self.accept()


def normalize_phone(value):
    phone = re.sub(r"\D", "", str(value or ""))
    if phone.startswith("00"):
        phone = phone[2:]
    if phone.startswith("0"):
        phone = "62" + phone[1:]
    elif phone.startswith("8"):
        phone = "62" + phone
    if not 9 <= len(phone) <= 15:
        return ""
    return phone


def save_send(
    contact, account_id, sender_phone, message, status, detail="",
    message_id=None, database_id=None, user_id=None
):
    delivery_status = (
        "SUCCESS" if status == "TERKIRIM" and message_id
        else "FAILED" if status in ("GAGAL", "GAGAL SIMPAN RIWAYAT")
        else "PERLU_DICEK" if status == "PERLU_DICEK"
        else "UNTRACKED"
    )
    with open_db() as connection:
        cursor = connection.execute(
            """
            INSERT INTO sends
                (phone, name, account_id, sender_phone, message, status,
                 detail, created_at, message_id, delivery_status,
                 delivery_detail, delivery_updated_at, database_id, user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                contact["phone"], contact.get("name", ""), account_id,
                sender_phone, message, status, detail,
                datetime.now().isoformat(timespec="seconds"),
                message_id, delivery_status,
                "Pesan diterima oleh WhatsApp; menunggu detail receipt."
                if delivery_status == "SUCCESS" and message_id else detail,
                datetime.now().isoformat(timespec="seconds"),
                database_id, user_id
            )
        )
        if delivery_status == "SUCCESS" and user_id is not None:
            worker = connection.execute(
                "SELECT role FROM users WHERE id=? AND active=1",
                (user_id,)
            ).fetchone()
            rate_row = connection.execute(
                "SELECT value FROM app_settings "
                "WHERE key='worker_rate_per_message'"
            ).fetchone()
            rate = int(rate_row["value"]) if rate_row else 0
            if worker and worker["role"] == "worker":
                if rate > 0:
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO worker_earnings
                            (user_id, send_id, amount, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            user_id, cursor.lastrowid, rate,
                            datetime.now().isoformat(timespec="seconds")
                        )
                    )
                inviter = connection.execute(
                    """
                    SELECT referred_by_user_id FROM users
                    WHERE id=? AND role='worker' AND active=1
                    """,
                    (user_id,)
                ).fetchone()
                affiliate_rate_row = connection.execute(
                    "SELECT value FROM app_settings "
                    "WHERE key='affiliate_rate_per_message'"
                ).fetchone()
                affiliate_rate = (
                    int(affiliate_rate_row["value"])
                    if affiliate_rate_row else 0
                )
                if (
                    inviter and inviter["referred_by_user_id"]
                    and affiliate_rate > 0
                ):
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO affiliate_earnings
                            (user_id, referred_worker_id, send_id, amount, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            inviter["referred_by_user_id"], user_id,
                            cursor.lastrowid, affiliate_rate,
                            datetime.now().isoformat(timespec="seconds")
                        )
                    )
        return cursor.lastrowid


def find_executable(names, paths=()):
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for path in paths:
        if Path(path).is_file():
            return str(path)
    return None


class SendWorker(QThread):
    update = Signal(int, str, str)

    def __init__(
        self, account_id, sender_phone, contacts, message_template,
        stop_event, delay_seconds, database_id, user_id
    ):
        super().__init__()
        self.account_id = account_id
        self.sender_phone = sender_phone
        self.contacts = contacts
        self.message_template = message_template
        self.stop_event = stop_event
        self.delay_seconds = delay_seconds
        self.database_id = database_id
        self.user_id = user_id

    def render_message(self, contact):
        return (
            self.message_template
            .replace("{nama}", contact.get("name") or "Pelanggan")
            .replace("{nomor}", contact["phone"])
        )

    def run(self):
        for index, contact in enumerate(self.contacts):
            if self.stop_event.is_set():
                break

            message = self.render_message(contact)
            stop_account_queue = False
            message_id = None
            try:
                response = requests.post(
                    BAILEYS_URL + "/send",
                    json={
                        "account_id": self.account_id,
                        "phone": contact["phone"],
                        "message": message
                    },
                    timeout=60
                )
                try:
                    result = response.json()
                except ValueError:
                    result = {"error": response.text[:1000]}

                if response.ok and result.get("ok") is True:
                    status = "TERKIRIM"
                    detail = result.get("message_id", "")
                    message_id = detail or None
                elif result.get("stop_account") is True:
                    status = "GAGAL"
                    stop_account_queue = True
                    detail = (
                        f"HTTP {response.status_code}: "
                        f"{result.get('error', 'Sesi dihentikan')}"
                    )
                    if result.get("detail"):
                        detail += f" | {result['detail']}"
                    detail += " | Nomor ini dapat dicoba lagi pada kampanye berikutnya."
                elif response.status_code == 408 or response.status_code >= 500:
                    status = (
                        "GAGAL"
                        if response.status_code == 502
                        and result.get("error") == "Baileys gagal mengirim pesan."
                        else "PERLU_DICEK"
                    )
                    detail = (
                        f"HTTP {response.status_code}: "
                        f"{result.get('error', 'Status pengiriman belum pasti')}"
                    )
                    if result.get("detail"):
                        detail += f" | {result['detail']}"
                else:
                    status = "GAGAL"
                    detail = (
                        f"HTTP {response.status_code}: "
                        f"{result.get('error', 'Pengiriman ditolak')}"
                    )
                    if result.get("detail"):
                        detail += f" | {result['detail']}"
                    if response.status_code == 409:
                        stop_account_queue = True
                        detail += (
                            " | Antrean akun ini dihentikan; nomor ini dapat "
                            "dicoba lagi pada kampanye berikutnya."
                        )
            except requests.Timeout as error:
                status = "PERLU_DICEK"
                detail = (
                    "Timeout: status pengiriman tidak pasti; "
                    f"periksa WhatsApp sebelum mengirim ulang. {error}"
                )
            except requests.RequestException as error:
                status = "PERLU_DICEK"
                detail = (
                    "Koneksi terputus sebelum hasil pengiriman diketahui; "
                    f"periksa WhatsApp sebelum mengirim ulang. {error}"
                )

            try:
                save_send(
                    contact,
                    self.account_id,
                    self.sender_phone,
                    message,
                    status,
                    detail,
                    message_id,
                    self.database_id,
                    self.user_id
                )
            except sqlite3.Error as error:
                status = "GAGAL SIMPAN RIWAYAT"
                detail = f"{detail} | Database: {error}"

            self.update.emit(
                self.account_id,
                f"{contact.get('name') or '-'} (+{contact['phone']})",
                f"{status}: {detail}"
            )

            if stop_account_queue:
                break

            if index < len(self.contacts) - 1:
                if self.stop_event.wait(self.delay_seconds):
                    break


class ActivityChart(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.values = [0] * 14
        self.setMinimumHeight(190)

    def set_values(self, values):
        self.values = values or [0] * 14
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        area = self.rect().adjusted(34, 16, -14, -28)
        maximum = max(max(self.values, default=0), 4)
        painter.setPen(QPen(Qt.lightGray, 1, Qt.DashLine))
        for line in range(5):
            y = area.top() + area.height() * line / 4
            painter.drawLine(area.left(), int(y), area.right(), int(y))

        points = []
        denominator = max(len(self.values) - 1, 1)
        for index, value in enumerate(self.values):
            x = area.left() + area.width() * index / denominator
            y = area.bottom() - area.height() * value / maximum
            points.append((int(x), int(y)))

        painter.setPen(QPen(Qt.darkGreen, 2))
        for first, second in zip(points, points[1:]):
            painter.drawLine(first[0], first[1], second[0], second[1])

        painter.setBrush(Qt.white)
        painter.setPen(QPen(Qt.darkGreen, 2))
        for x, y in points:
            painter.drawEllipse(x - 3, y - 3, 6, 6)


class BrandedBackground(QWidget):
    def __init__(self, image_path, parent=None):
        super().__init__(parent)
        self.background_image = QPixmap(str(image_path))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#f5f7f8"))
        if self.background_image.isNull():
            return

        image = self.background_image.scaled(
            self.size(),
            Qt.KeepAspectRatioByExpanding,
            Qt.SmoothTransformation
        )
        x = (self.width() - image.width()) // 2
        y = (self.height() - image.height()) // 2
        painter.setOpacity(0.10)
        painter.drawPixmap(x, y, image)


class App(QMainWindow):
    def __init__(self, user):
        super().__init__()
        initialize_db()
        self.user = user
        self.allowed_pages = (
            {"Overview", "Campaigns", "Templates", "Contacts", "Logs",
             "Devices", "AI Assistant", "Apps", "Users", "Withdrawals"}
            if user["role"] == "owner"
            else {"Overview", "Campaigns", "Devices", "Wallet", "Affiliate"}
        )
        self.logout_requested = False
        self.setWindowTitle("Luanyi Blast")
        if not QPixmap(str(LOGO_PATH)).isNull():
            self.setWindowIcon(QIcon(str(LOGO_PATH)))
        self.resize(1280, 820)
        self.setMinimumSize(1050, 700)
        self.service_process = None
        self.workers = []
        self.stop_event = threading.Event()
        self.delivery_sequence = 0
        self.selected_account_ids = None
        self.send_account_checks = {}
        self.known_send_account_ids = set()

        self.pages = QStackedWidget()
        self.page_indices = {}
        self.nav_buttons = {}
        self.create_shell()
        self.build_dashboard()
        self.build_accounts_tab()
        self.build_contacts_tab()
        self.build_templates_tab()
        self.build_send_tab()
        if self.user["role"] == "owner":
            self.build_history_tab()
        self.build_placeholder("AI Assistant", "Asisten AI")
        self.build_placeholder("Apps", "Aplikasi")
        if self.user["role"] == "owner":
            self.build_users_tab()
            self.build_withdrawals_tab()
        else:
            self.build_wallet_tab()
            self.build_affiliate_tab()
        self.show_page(
            "Overview" if self.user["role"] == "owner" else "Campaigns"
        )

        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self.refresh_sessions)
        self.status_timer.start(3000)
        self.delivery_timer = QTimer(self)
        self.delivery_timer.timeout.connect(self.sync_delivery_statuses)
        self.delivery_timer.start(1000)
        self.refresh_all()

    def create_shell(self):
        root = BrandedBackground(LOGO_PATH)
        root.setObjectName("appRoot")
        root_layout = QHBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(205)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(14, 18, 14, 16)
        side_layout.setSpacing(8)

        brand = QWidget()
        brand_layout = QHBoxLayout(brand)
        brand_layout.setContentsMargins(0, 0, 0, 0)
        brand_layout.setSpacing(8)
        logo = QLabel()
        logo.setObjectName("brandLogo")
        logo.setFixedSize(58, 58)
        logo_pixmap = QPixmap(str(LOGO_PATH))
        if not logo_pixmap.isNull():
            logo.setPixmap(
                logo_pixmap.scaled(
                    58, 58, Qt.KeepAspectRatio, Qt.SmoothTransformation
                )
            )
        brand_text = QLabel("LUANYI\nBLAST")
        brand_text.setObjectName("brand")
        brand_layout.addWidget(logo)
        brand_layout.addWidget(brand_text, 1)
        side_layout.addWidget(brand)
        side_layout.addSpacing(18)

        entries = (
            [
                ("Overview", "⌂"),
                ("Campaigns", "➤"),
                ("Templates", "▤"),
                ("Contacts", "♧"),
                ("Logs", "☷"),
                ("Devices", "▣"),
                ("AI Assistant", "✧"),
                ("Apps", "▦"),
                ("Users", "♙"),
                ("Withdrawals", "Rp"),
            ]
            if self.user["role"] == "owner"
            else [
                ("Overview", "⌂"), ("Devices", "▣"),
                ("Campaigns", "➤"), ("Wallet", "Rp"), ("Affiliate", "♧")
            ]
        )
        for name, icon in entries:
            button = QPushButton(f"{icon}   {name}")
            button.setObjectName("navButton")
            button.setCheckable(True)
            button.clicked.connect(
                lambda checked=False, page=name: self.show_page(page)
            )
            side_layout.addWidget(button)
            self.nav_buttons[name] = button

        side_layout.addStretch()
        upgrade = QLabel("✦  Upgrade plan\n\nKelola informasi produk\nkepada pelanggan Anda.")
        upgrade.setObjectName("upgradeCard")
        upgrade.setWordWrap(True)
        side_layout.addWidget(upgrade)
        profile = QLabel(
            f"●  {self.user['username']}\n    "
            f"{'Owner' if self.user['role'] == 'owner' else 'Worker'}"
        )
        profile.setObjectName("profileCard")
        side_layout.addWidget(profile)
        root_layout.addWidget(sidebar)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(26, 18, 26, 22)
        content_layout.setSpacing(16)

        topbar = QHBoxLayout()
        self.page_title = QLabel("Overview")
        self.page_title.setObjectName("pageTitle")
        topbar.addWidget(self.page_title)
        topbar.addStretch()
        self.system_badge = QLabel("●  System Online")
        self.system_badge.setObjectName("onlineBadge")
        topbar.addWidget(self.system_badge)
        logout_button = QPushButton("Keluar")
        logout_button.clicked.connect(self.logout)
        topbar.addWidget(logout_button)
        self.new_campaign_button = QPushButton("+  New Campaign")
        self.new_campaign_button.setObjectName("primaryButton")
        self.new_campaign_button.clicked.connect(
            lambda: self.show_page("Campaigns")
        )
        topbar.addWidget(self.new_campaign_button)
        content_layout.addLayout(topbar)
        content_layout.addWidget(self.pages, 1)
        root_layout.addWidget(content, 1)
        self.setCentralWidget(root)
        self.setStyleSheet("""
            QWidget {
                background: transparent;
                color: #202b35;
                font-family: "Segoe UI";
                font-size: 10pt;
            }
            QWidget#appRoot { background: transparent; }
            QLabel { background: transparent; }
            QFrame#sidebar { background: #ffffff; border-right: 1px solid #e6eaed; }
            QLabel#brand { color: #142a35; font-size: 13pt; font-weight: 800; padding: 4px 0; }
            QLabel#brandLogo { background: #ffffff; border-radius: 8px; }
            QPushButton#navButton {
                text-align: left; background: transparent; border: 0;
                border-radius: 8px; padding: 11px 10px; color: #586571;
            }
            QPushButton#navButton:hover { background: #f0f7f4; color: #128451; }
            QPushButton#navButton:checked {
                background: #e7f5ee; color: #128451; font-weight: 700;
            }
            QLabel#upgradeCard {
                background: #eef8f2; color: #3b6a51;
                border-radius: 10px; padding: 14px; font-size: 9pt;
            }
            QLabel#profileCard {
                border-top: 1px solid #e8ecef; padding: 12px 4px 2px;
                color: #36434e; font-weight: 600;
            }
            QLabel#pageTitle { font-size: 19pt; font-weight: 750; color: #17232c; }
            QLabel#onlineBadge {
                color: #188452; background: #e9f7ef;
                border-radius: 12px; padding: 7px 12px;
            }
            QPushButton#primaryButton {
                color: white; background: #15945d; border: 0;
                border-radius: 8px; padding: 10px 16px; font-weight: 700;
            }
            QPushButton#primaryButton:hover { background: #0e7e4e; }
            QFrame#card {
                background: white; border: 1px solid #e8ecef;
                border-radius: 12px;
            }
            QLabel#sectionTitle { color: #25313b; font-weight: 700; font-size: 11pt; }
            QLabel#metricValue { color: #1d2b35; font-size: 22pt; font-weight: 750; }
            QLabel#muted { color: #7a8791; font-size: 9pt; }
            QLineEdit, QPlainTextEdit, QComboBox {
                background: white; border: 1px solid #dfe5e8;
                border-radius: 7px; padding: 8px;
            }
            QTableWidget {
                background: white; border: 1px solid #e5eaed;
                gridline-color: #edf0f2; border-radius: 8px;
            }
            QHeaderView::section {
                background: #f4f7f8; color: #52616b; border: 0;
                padding: 8px; font-weight: 650;
            }
            QPushButton {
                background: white; border: 1px solid #dfe5e8;
                border-radius: 7px; padding: 8px 12px;
            }
            QPushButton:hover { background: #f1f8f4; }
            QProgressBar {
                background: #eaf0ed; border: 0; border-radius: 6px;
                text-align: center; height: 12px;
            }
            QProgressBar::chunk { background: #25a66c; border-radius: 6px; }
        """)

    def add_page(self, name, page):
        self.page_indices[name] = self.pages.addWidget(page)

    def show_page(self, name):
        if name not in self.page_indices or name not in self.allowed_pages:
            return
        self.pages.setCurrentIndex(self.page_indices[name])
        self.page_title.setText(name)
        for page_name, button in self.nav_buttons.items():
            button.setChecked(page_name == name)
        if name == "Users":
            self.refresh_users()
        elif name == "Withdrawals":
            self.refresh_withdrawals()
        elif name == "Wallet":
            self.refresh_wallet()
        elif name == "Affiliate":
            self.refresh_affiliate()

    def logout(self):
        if any(worker.isRunning() for worker in self.workers):
            QMessageBox.warning(
                self, "Antrean masih berjalan",
                "Hentikan dan tunggu antrean selesai sebelum keluar."
            )
            return
        self.logout_requested = True
        self.close()

    @staticmethod
    def card(title=None):
        frame = QFrame()
        frame.setObjectName("card")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)
        if title:
            label = QLabel(title)
            label.setObjectName("sectionTitle")
            layout.addWidget(label)
        return frame, layout

    def build_dashboard(self):
        if self.user["role"] == "worker":
            self.build_worker_dashboard()
            return
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(14)

        welcome = QFrame()
        welcome.setObjectName("welcomeBanner")
        welcome.setStyleSheet(
            "QFrame#welcomeBanner { background:#e9f7ef; border:1px solid #d9eee2; "
            "border-radius:12px; }"
        )
        welcome_layout = QHBoxLayout(welcome)
        welcome_text = QVBoxLayout()
        headline = QLabel("👋  Selamat datang di Luanyi Blast!")
        headline.setStyleSheet("font-size:15pt;font-weight:750;color:#18382a")
        subtitle = QLabel("Ringkasan aktivitas WhatsApp dan informasi produk Anda.")
        subtitle.setObjectName("muted")
        welcome_text.addWidget(headline)
        welcome_text.addWidget(subtitle)
        welcome_layout.addLayout(welcome_text, 1)
        welcome_layout.addWidget(QLabel("✦"))
        outer.addWidget(welcome)

        cards = QGridLayout()
        cards.setSpacing(12)
        self.metric_values = {}
        metric_specs = [
            ("campaigns", "Pesan Terkirim", "➤", "#e7f7ef"),
            ("templates", "Message Templates", "▤", "#edf3ff"),
            ("contacts", "Total Contacts", "♧", "#f4efff"),
            ("devices", "Connected Devices", "▣", "#fff4e9"),
        ]
        for index, (key, title, icon, tint) in enumerate(metric_specs):
            card, layout = self.card()
            line = QHBoxLayout()
            badge = QLabel(icon)
            badge.setAlignment(Qt.AlignCenter)
            badge.setFixedSize(38, 38)
            badge.setStyleSheet(
                f"background:{tint};border-radius:9px;font-size:16pt;"
            )
            text = QVBoxLayout()
            name = QLabel(title)
            name.setObjectName("muted")
            value = QLabel("0")
            value.setObjectName("metricValue")
            text.addWidget(name)
            text.addWidget(value)
            line.addWidget(badge)
            line.addSpacing(8)
            line.addLayout(text, 1)
            card.setMinimumHeight(98)
            layout.addLayout(line)
            cards.addWidget(card, 0, index)
            self.metric_values[key] = value
        outer.addLayout(cards)

        content_grid = QGridLayout()
        content_grid.setSpacing(12)
        performance, performance_layout = self.card("Performance Overview")
        self.performance_values = {}
        perf_row = QHBoxLayout()
        for key, title, color in (
            ("sent", "Messages Sent", "#15844f"),
            ("failed", "Failed Messages", "#cb4747"),
            ("rate", "Success Rate", "#386ac0"),
        ):
            item = QFrame()
            item.setStyleSheet(
                f"background:{'#eef8f2' if key == 'sent' else '#fff1f1' if key == 'failed' else '#eff4ff'};"
                "border-radius:9px;"
            )
            item_layout = QVBoxLayout(item)
            item_layout.setContentsMargins(12, 10, 12, 10)
            heading = QLabel(title)
            heading.setObjectName("muted")
            value = QLabel("0")
            value.setStyleSheet(f"font-size:17pt;font-weight:750;color:{color}")
            item_layout.addWidget(heading)
            item_layout.addWidget(value)
            perf_row.addWidget(item)
            self.performance_values[key] = value
        performance_layout.addLayout(perf_row)

        chart_title = QLabel("Message Activity · Last 14 days")
        chart_title.setObjectName("sectionTitle")
        performance_layout.addWidget(chart_title)
        self.activity_chart = ActivityChart()
        performance_layout.addWidget(self.activity_chart)
        content_grid.addWidget(performance, 0, 0, 2, 1)

        info, info_layout = self.card("Account Information")
        self.account_info = QLabel("WhatsApp sessions will appear here.")
        self.account_info.setObjectName("muted")
        self.account_info.setWordWrap(True)
        info_layout.addWidget(self.account_info)
        content_grid.addWidget(info, 0, 1)

        recent, recent_layout = self.card("Recent Activity")
        self.recent_activity = QLabel("Belum ada aktivitas pengiriman.")
        self.recent_activity.setObjectName("muted")
        self.recent_activity.setWordWrap(True)
        recent_layout.addWidget(self.recent_activity)
        content_grid.addWidget(recent, 1, 1)
        content_grid.setColumnStretch(0, 3)
        content_grid.setColumnStretch(1, 2)
        outer.addLayout(content_grid, 1)
        self.add_page("Overview", page)

    def build_worker_dashboard(self):
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(14)

        welcome = QFrame()
        welcome.setStyleSheet(
            "QFrame {background:#193a2d;color:white;border-radius:12px;}"
        )
        welcome_layout = QVBoxLayout(welcome)
        welcome_layout.addWidget(QLabel(
            f"Selamat datang, {self.user['username']}!"
        ))
        subtitle = QLabel(
            "Kelola perangkat WhatsApp dan pantau penghasilan Anda."
        )
        subtitle.setStyleSheet("color:#d5e5dc")
        welcome_layout.addWidget(subtitle)
        outer.addWidget(welcome)

        metrics = QGridLayout()
        self.worker_metric_values = {}
        for index, (key, title) in enumerate((
            ("earnings", "Total penghasilan"),
            ("sent", "Pesan sukses"),
            ("devices", "Perangkat aktif"),
            ("affiliate", "Bonus afiliasi"),
        )):
            card, card_layout = self.card(title)
            value = QLabel("0")
            value.setObjectName("metricValue")
            card_layout.addWidget(value)
            metrics.addWidget(card, index // 2, index % 2)
            self.worker_metric_values[key] = value
        outer.addLayout(metrics)

        profile_card, profile_layout = self.card(
            "Aturan profil WhatsApp"
        )
        profile_note = QLabel(
            "Lihat foto dan nama yang ditetapkan owner di menu Wallet, "
            "lalu konfirmasikan sebelum mengirim."
        )
        profile_note.setWordWrap(True)
        profile_layout.addWidget(profile_note)
        outer.addWidget(profile_card)

        actions = QHBoxLayout()
        for label, page_name in (
            ("Perangkat WhatsApp", "Devices"),
            ("Kirim pesan", "Campaigns"),
            ("Tarik saldo", "Wallet"),
            ("Program afiliasi", "Affiliate"),
        ):
            button = QPushButton(label)
            button.clicked.connect(
                lambda checked=False, target=page_name: self.show_page(target)
            )
            actions.addWidget(button)
        outer.addLayout(actions)
        self.add_page("Overview", page)

    def build_placeholder(self, name, title):
        page = QWidget()
        layout = QVBoxLayout(page)
        card, card_layout = self.card(title)
        note = QLabel("Bagian ini belum tersedia di versi desktop lokal.")
        note.setObjectName("muted")
        card_layout.addWidget(note)
        layout.addWidget(card)
        layout.addStretch()
        self.add_page(name, page)

    def refresh_dashboard(self):
        if not hasattr(self, "metric_values"):
            return
        if self.user["role"] == "worker":
            self.refresh_worker_dashboard()
            return
        with open_db() as connection:
            total_contacts = connection.execute(
                "SELECT COUNT(*) FROM contacts"
            ).fetchone()[0]
            templates = connection.execute(
                "SELECT COUNT(*) FROM templates"
            ).fetchone()[0]
            sent = connection.execute(
                "SELECT COUNT(*) FROM sends WHERE delivery_status='SUCCESS'"
            ).fetchone()[0]
            failed = connection.execute(
                """
                SELECT COUNT(*) FROM sends
                WHERE delivery_status='FAILED'
                   OR status IN ('GAGAL','GAGAL SIMPAN RIWAYAT')
                """
            ).fetchone()[0]
            recent_rows = connection.execute(
                """
                SELECT created_at, name, phone, status, delivery_status
                FROM sends ORDER BY id DESC LIMIT 4
                """
            ).fetchall()
            activity_rows = connection.execute(
                """
                SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS total
                FROM sends
                WHERE delivery_status='SUCCESS'
                  AND created_at >= date('now', '-13 days')
                GROUP BY day
                ORDER BY day
                """
            ).fetchall()

        try:
            sessions = requests.get(BAILEYS_URL + "/sessions", timeout=2).json()
            online = sum(
                session.get("status") == "CONNECTED"
                for session in sessions
            )
        except (requests.RequestException, ValueError):
            sessions = []
            online = 0

        self.metric_values["campaigns"].setText(str(sent))
        self.metric_values["templates"].setText(str(templates))
        self.metric_values["contacts"].setText(str(total_contacts))
        self.metric_values["devices"].setText(f"{online}/{len(sessions)}")

        attempted = sent + failed
        rate = (sent / attempted * 100) if attempted else 0
        self.performance_values["sent"].setText(str(sent))
        self.performance_values["failed"].setText(str(failed))
        self.performance_values["rate"].setText(f"{rate:.1f}%")

        activity_by_day = {row["day"]: row["total"] for row in activity_rows}
        today = datetime.now().date()
        values = []
        for offset in range(13, -1, -1):
            day = today.fromordinal(today.toordinal() - offset).isoformat()
            values.append(activity_by_day.get(day, 0))
        self.activity_chart.set_values(values)

        if sessions:
            self.account_info.setText("\n".join(
                f"Account {session.get('id')}: "
                f"{session.get('status')}"
                + (f" · {session.get('phone')}" if session.get("phone") else "")
                for session in sessions
            ))
        else:
            self.account_info.setText("Service offline. Hubungkan akun di Devices.")

        if recent_rows:
            self.recent_activity.setText("\n\n".join(
                f"{row['created_at']}  ·  {row['delivery_status']}\n"
                f"{row['name'] or 'Pelanggan'} (+{row['phone']})"
                for row in recent_rows
            ))
        else:
            self.recent_activity.setText("Belum ada aktivitas pengiriman.")

    def refresh_worker_dashboard(self):
        if not hasattr(self, "worker_metric_values"):
            return
        with open_db() as connection:
            sent = connection.execute(
                """
                SELECT COUNT(*) FROM sends
                WHERE user_id=? AND delivery_status='SUCCESS'
                """,
                (self.user["id"],)
            ).fetchone()[0]
            earned = connection.execute(
                """
                SELECT COALESCE(SUM(amount), 0) FROM worker_earnings
                WHERE user_id=?
                """,
                (self.user["id"],)
            ).fetchone()[0]
            affiliate = connection.execute(
                """
                SELECT COALESCE(SUM(amount), 0) FROM affiliate_earnings
                WHERE user_id=?
                """,
                (self.user["id"],)
            ).fetchone()[0]
        sessions = []
        try:
            response = requests.get(BAILEYS_URL + "/sessions", timeout=2)
            if response.ok:
                all_sessions = response.json()
                visible_ids = visible_account_ids(self.user) or set()
                sessions = [
                    session for session in all_sessions
                    if session.get("id") in visible_ids
                ]
        except (requests.RequestException, ValueError):
            sessions = []
        online = sum(
            session.get("status") == "CONNECTED" for session in sessions
        )
        self.worker_metric_values["earnings"].setText(
            f"Rp{earned + affiliate:,}"
        )
        self.worker_metric_values["sent"].setText(str(sent))
        self.worker_metric_values["devices"].setText(
            f"{online} aktif / {len(sessions)}"
        )
        self.worker_metric_values["affiliate"].setText(f"Rp{affiliate:,}")

    def build_accounts_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel(
            "Tambahkan perangkat WhatsApp milik akun ini. Jumlah perangkat "
            "yang dapat berjalan bersamaan bergantung pada komputer. "
            "Pilih pairing QR atau kode melalui WhatsApp → Perangkat tertaut."
        ))
        add_button = QPushButton(
            "Tambah perangkat WhatsApp"
            if self.user["role"] == "worker" else "Tambah perangkat"
        )
        add_button.clicked.connect(self.add_account)
        layout.addWidget(add_button)

        self.accounts_list = QVBoxLayout()
        self.accounts_list.setAlignment(Qt.AlignTop)
        accounts_widget = QWidget()
        accounts_widget.setLayout(self.accounts_list)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(accounts_widget)
        layout.addWidget(scroll, 1)
        self.account_rows = {}
        layout.addStretch()
        self.add_page("Devices", page)

    def build_contacts_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel(
            "Impor CSV (nomor di kolom pertama, nama di kolom kedua) "
            "atau TXT (satu nomor per baris), lalu pilih database tujuan."
        ))
        import_button = QPushButton("Impor TXT / CSV")
        import_button.clicked.connect(self.import_contacts)
        layout.addWidget(import_button)
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Tampilkan database:"))
        self.contact_database_filter = QComboBox()
        self.contact_database_filter.addItem("Semua database", None)
        self.contact_database_filter.currentIndexChanged.connect(
            self.refresh_contacts
        )
        filter_row.addWidget(self.contact_database_filter)
        filter_row.addStretch()
        layout.addLayout(filter_row)
        self.contacts_table = QTableWidget(0, 3)
        self.contacts_table.setHorizontalHeaderLabels(
            ["Nama", "Nomor", "Nama DB"]
        )
        self.contacts_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.contacts_table, 1)
        self.add_page("Contacts", page)

    def build_templates_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        form = QFormLayout()
        self.template_name = QLineEdit("Info produk")
        self.template_body = QPlainTextEdit()
        self.template_body.setPlaceholderText(
            "Gunakan {nama} dan {nomor} sebagai placeholder."
        )
        self.template_database_choice = QComboBox()
        self.template_database_choice.currentIndexChanged.connect(
            self.load_database_template
        )
        form.addRow("Hubungkan template ke DB", self.template_database_choice)
        form.addRow("Nama template", self.template_name)
        form.addRow("Isi pesan", self.template_body)
        layout.addLayout(form)
        save_button = QPushButton("Simpan & hubungkan ke DB")
        save_button.clicked.connect(self.save_template)
        layout.addWidget(save_button)
        self.templates_table = QTableWidget(0, 2)
        self.templates_table.setHorizontalHeaderLabels(["Nama", "Isi"])
        self.templates_table.horizontalHeader().setStretchLastSection(True)
        self.templates_table.cellClicked.connect(self.select_template)
        layout.addWidget(self.templates_table, 1)
        self.add_page("Templates", page)

    def build_send_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel("Pilih database kontak untuk blast:"))
        self.send_database_choice = QComboBox()
        self.send_database_choice.currentIndexChanged.connect(
            self.update_send_template_status
        )
        layout.addWidget(self.send_database_choice)
        self.send_template_status = QLabel("Template belum diatur untuk DB ini.")
        layout.addWidget(self.send_template_status)
        layout.addWidget(QLabel("Pilih sesi WhatsApp yang akan mengirim:"))
        account_actions = QHBoxLayout()
        select_all_button = QPushButton("Pilih semua sesi online")
        select_all_button.clicked.connect(self.select_all_send_accounts)
        clear_selection_button = QPushButton("Kosongkan pilihan")
        clear_selection_button.clicked.connect(self.clear_send_account_selection)
        account_actions.addWidget(select_all_button)
        account_actions.addWidget(clear_selection_button)
        account_actions.addStretch()
        layout.addLayout(account_actions)

        self.send_accounts_layout = QVBoxLayout()
        self.send_accounts_layout.setAlignment(Qt.AlignTop)
        send_accounts_widget = QWidget()
        send_accounts_widget.setLayout(self.send_accounts_layout)
        send_accounts_scroll = QScrollArea()
        send_accounts_scroll.setWidgetResizable(True)
        send_accounts_scroll.setMaximumHeight(150)
        send_accounts_scroll.setWidget(send_accounts_widget)
        layout.addWidget(send_accounts_scroll)

        delay_row = QHBoxLayout()
        delay_row.addWidget(QLabel("Jeda antar pesan per sesi:"))
        self.send_delay = QDoubleSpinBox()
        self.send_delay.setRange(1.0, 60.0)
        self.send_delay.setSingleStep(1.0)
        self.send_delay.setDecimals(0)
        self.send_delay.setValue(1.0)
        self.send_delay.setSuffix(" detik")
        delay_row.addWidget(self.send_delay)
        delay_row.addStretch()
        layout.addLayout(delay_row)

        layout.addWidget(QLabel(
            "Kontak dibagi bergiliran hanya ke sesi yang dipilih. "
            "Jeda berlaku untuk setiap sesi."
        ))
        buttons = QHBoxLayout()
        self.start_button = QPushButton("MULAI ANTREAN OTOMATIS")
        self.start_button.clicked.connect(self.start_sending)
        self.stop_button = QPushButton("HENTIKAN")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop_sending)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        layout.addLayout(buttons)
        self.progress = QProgressBar()
        layout.addWidget(self.progress)
        self.send_status = QPlainTextEdit()
        self.send_status.setReadOnly(True)
        layout.addWidget(self.send_status, 1)
        self.add_page("Campaigns", page)

    def build_history_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        buttons = QHBoxLayout()
        refresh_button = QPushButton("Muat ulang riwayat")
        refresh_button.clicked.connect(self.refresh_history)
        buttons.addWidget(refresh_button)
        clear_button = QPushButton("Hapus seluruh database")
        clear_button.clicked.connect(self.clear_database)
        clear_button.setVisible(self.user["role"] == "owner")
        buttons.addWidget(clear_button)
        export_button = QPushButton("Ekspor laporan CSV / TXT")
        export_button.clicked.connect(self.export_report_csv)
        buttons.addWidget(export_button)
        self.history_filter = QComboBox()
        self.history_filter.addItem("Semua status", "")
        self.history_filter.addItem("Sukses", "SUCCESS")
        self.history_filter.addItem("Gagal", "FAILED")
        self.history_filter.addItem("Menunggu", "PENDING")
        self.history_filter.addItem("Perlu dicek", "PERLU_DICEK")
        self.history_filter.addItem("Tidak dilacak", "UNTRACKED")
        self.history_filter.currentIndexChanged.connect(
            lambda _index: self.refresh_history()
        )
        buttons.addWidget(self.history_filter)
        layout.addLayout(buttons)
        self.history_status = QLabel("Belum memuat riwayat.")
        layout.addWidget(self.history_status)
        self.history_table = QTableWidget(0, 8)
        self.history_table.setHorizontalHeaderLabels([
            "Waktu", "Akun", "Nomor Pengirim", "Nama Target",
            "Nomor Target", "Status Kirim", "Status Centang", "Detail"
        ])
        self.history_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.history_table, 1)
        self.add_page("Logs", page)

    def build_users_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel(
            "Worker mendaftar melalui halaman login. Atur tarif komisi "
            "per pesan; tarif baru berlaku untuk pesan berikutnya."
        ))
        profile_card, profile_layout = self.card(
            "Profil WhatsApp yang wajib dipasang worker"
        )
        profile_form = QFormLayout()
        self.worker_required_name = QLineEdit(
            get_app_setting("worker_required_profile_name")
        )
        self.worker_required_name.setPlaceholderText(
            "Nama tampilan yang harus digunakan"
        )
        profile_form.addRow("Nama WhatsApp", self.worker_required_name)
        profile_layout.addLayout(profile_form)
        photo_row = QHBoxLayout()
        self.worker_profile_photo_status = QLabel()
        photo_row.addWidget(self.worker_profile_photo_status, 1)
        upload_photo = QPushButton("Unggah foto target")
        upload_photo.clicked.connect(self.upload_worker_profile_photo)
        photo_row.addWidget(upload_photo)
        profile_layout.addLayout(photo_row)
        save_profile = QPushButton("Simpan aturan profil")
        save_profile.clicked.connect(self.save_worker_profile_requirements)
        profile_layout.addWidget(save_profile)
        layout.addWidget(profile_card)
        self.refresh_worker_profile_settings()
        rate_row = QHBoxLayout()
        rate_row.addWidget(QLabel("Tarif per pesan (rupiah):"))
        self.worker_rate = QSpinBox()
        self.worker_rate.setRange(0, 1_000_000_000)
        self.worker_rate.setGroupSeparatorShown(True)
        with open_db() as connection:
            rate = connection.execute(
                "SELECT value FROM app_settings "
                "WHERE key='worker_rate_per_message'"
            ).fetchone()
        self.worker_rate.setValue(int(rate["value"]) if rate else 0)
        rate_row.addWidget(self.worker_rate)
        rate_button = QPushButton("Simpan tarif")
        rate_button.clicked.connect(self.save_worker_rate)
        rate_row.addWidget(rate_button)
        rate_row.addStretch()
        layout.addLayout(rate_row)
        affiliate_rate_row = QHBoxLayout()
        affiliate_rate_row.addWidget(QLabel("Bonus referral per pesan (rupiah):"))
        self.affiliate_rate = QSpinBox()
        self.affiliate_rate.setRange(0, 1_000_000_000)
        self.affiliate_rate.setGroupSeparatorShown(True)
        self.affiliate_rate.setValue(
            int(get_app_setting("affiliate_rate_per_message", "0"))
        )
        affiliate_rate_row.addWidget(self.affiliate_rate)
        affiliate_rate_button = QPushButton("Simpan bonus")
        affiliate_rate_button.clicked.connect(self.save_affiliate_rate)
        affiliate_rate_row.addWidget(affiliate_rate_button)
        affiliate_rate_row.addStretch()
        layout.addLayout(affiliate_rate_row)
        add_button = QPushButton("Daftarkan worker")
        add_button.setObjectName("primaryButton")
        add_button.clicked.connect(self.add_worker_account)
        layout.addWidget(add_button)
        self.users_table = QTableWidget(0, 9)
        self.users_table.setHorizontalHeaderLabels(
            ["Nama", "Username", "Referral", "Pencairan", "Penyedia",
             "Nomor tujuan", "Pemilik rekening", "Saldo", "Status/Aksi"]
        )
        self.users_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.users_table, 1)
        self.add_page("Users", page)
        self.refresh_users()

    def refresh_worker_profile_settings(self):
        if not hasattr(self, "worker_profile_photo_status"):
            return
        self.worker_required_name.setText(
            get_app_setting("worker_required_profile_name")
        )
        photo_path = get_app_setting("worker_required_profile_photo")
        self.worker_profile_photo_status.setText(
            f"Foto terpilih: {Path(photo_path).name}"
            if photo_path and Path(photo_path).is_file()
            else "Foto belum diunggah."
        )

    def upload_worker_profile_photo(self):
        filename, _ = QFileDialog.getOpenFileName(
            self, "Pilih foto profil target", "",
            "Gambar (*.jpg *.jpeg *.png *.webp)"
        )
        if not filename:
            return
        source = Path(filename)
        if source.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
            QMessageBox.warning(
                self, "Format tidak didukung",
                "Pilih file JPG, PNG, atau WEBP."
            )
            return
        try:
            if source.stat().st_size > 10 * 1024 * 1024:
                raise ValueError("Ukuran gambar maksimal 10 MB.")
            reader = QImageReader(str(source))
            dimensions = reader.size()
            if (
                not dimensions.isValid()
                or dimensions.width() * dimensions.height() > 30_000_000
            ):
                raise ValueError(
                    "Dimensi gambar tidak valid atau terlalu besar."
                )
            image = QPixmap.fromImage(reader.read())
            if image.isNull():
                raise ValueError("File tidak dapat dibaca sebagai gambar.")
            target = DATA / (
                f"worker_profile_photo_{secrets.token_hex(8)}"
                f"{source.suffix.lower()}"
            )
            if source.resolve() != target.resolve():
                shutil.copyfile(source, target)
            with open_db() as connection:
                connection.execute(
                    """
                    INSERT INTO app_settings(key, value)
                    VALUES ('worker_required_profile_photo', ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                    """,
                    (str(target),)
                )
                connection.execute(
                    "UPDATE users SET profile_acknowledged_at=NULL "
                    "WHERE role='worker'"
                )
        except (OSError, sqlite3.Error, ValueError) as error:
            QMessageBox.critical(
                self, "Gagal menyimpan foto profil", str(error)
            )
            return
        self.refresh_worker_profile_settings()
        QMessageBox.information(
            self, "Foto profil diunggah",
            "Foto target tersimpan. Worker perlu mengonfirmasi kembali "
            "setelah memasang foto terbaru."
        )

    def save_worker_profile_requirements(self):
        name = self.worker_required_name.text().strip()
        if not name:
            QMessageBox.warning(
                self, "Nama belum diisi",
                "Masukkan nama WhatsApp yang wajib dipasang worker."
            )
            return
        photo_path = get_app_setting("worker_required_profile_photo")
        if not photo_path or not Path(photo_path).is_file():
            QMessageBox.warning(
                self, "Foto belum diunggah",
                "Unggah foto target sebelum menyimpan aturan profil."
            )
            return
        try:
            with open_db() as connection:
                connection.execute(
                    """
                    INSERT INTO app_settings(key, value)
                    VALUES ('worker_required_profile_name', ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                    """,
                    (name,)
                )
                connection.execute(
                    "UPDATE users SET profile_acknowledged_at=NULL "
                    "WHERE role='worker'"
                )
        except sqlite3.Error as error:
            QMessageBox.critical(
                self, "Gagal menyimpan aturan profil", str(error)
            )
            return
        QMessageBox.information(
            self, "Aturan profil disimpan",
            "Nama dan foto target sudah tersedia untuk worker."
        )

    def save_worker_rate(self):
        try:
            set_worker_rate(self.worker_rate.value())
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.critical(self, "Gagal menyimpan tarif", str(error))
            return
        QMessageBox.information(
            self, "Tarif diperbarui",
            f"Tarif worker sekarang Rp{self.worker_rate.value():,} "
            "per pesan yang diterima WhatsApp."
        )

    def save_affiliate_rate(self):
        try:
            set_affiliate_rate(self.affiliate_rate.value())
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.critical(
                self, "Gagal menyimpan bonus afiliasi", str(error)
            )
            return
        QMessageBox.information(
            self, "Bonus afiliasi diperbarui",
            f"Bonus referral sekarang Rp{self.affiliate_rate.value():,} "
            "per pesan sukses dari worker undangan."
        )

    def refresh_users(self):
        if not hasattr(self, "users_table"):
            return
        try:
            with open_db() as connection:
                users = connection.execute(
                    """
                    SELECT id, username, active, full_name, referral_code,
                           payout_type, payout_provider, payout_account,
                           payout_name
                    FROM users WHERE role='worker'
                    ORDER BY username COLLATE NOCASE
                    """
                ).fetchall()
                balances = {
                    user["id"]: worker_balance(connection, user["id"])
                    for user in users
                }
        except sqlite3.Error as error:
            QMessageBox.critical(
                self, "Gagal memuat akun worker", str(error)
            )
            return
        self.users_table.setRowCount(len(users))
        for row_index, user in enumerate(users):
            values = (
                user["full_name"], user["username"], user["referral_code"],
                user["payout_type"], user["payout_provider"],
                user["payout_account"], user["payout_name"],
                f"Rp{balances[user['id']]:,}"
            )
            for column, value in enumerate(values):
                self.users_table.setItem(
                    row_index, column, QTableWidgetItem(str(value or ""))
                )
            active = bool(user["active"])
            button = QPushButton("Nonaktifkan" if active else "Aktifkan")
            button.clicked.connect(
                lambda checked=False, user_id=user["id"], enabled=active:
                self.set_worker_active(user_id, not enabled)
            )
            self.users_table.setCellWidget(row_index, 8, button)

    def add_worker_account(self):
        dialog = WorkerRegistrationDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        self.refresh_users()
        QMessageBox.information(
            self, "Akun worker terdaftar",
            f"Akun '{dialog.user['username']}' siap digunakan."
        )

    def set_worker_active(self, user_id, active):
        action = "mengaktifkan" if active else "menonaktifkan"
        answer = QMessageBox.question(
            self, f"Konfirmasi {action} akun",
            f"Apakah Anda yakin ingin {action} akun worker ini?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if answer != QMessageBox.Yes:
            return
        try:
            with open_db() as connection:
                connection.execute(
                    "UPDATE users SET active=? WHERE id=? AND role='worker'",
                    (int(active), user_id)
                )
        except sqlite3.Error as error:
            QMessageBox.critical(
                self, "Gagal mengubah akun worker", str(error)
            )
            return
        self.refresh_users()

    def build_wallet_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        balance_card, balance_layout = self.card("Saldo worker")
        self.wallet_balance = QLabel("Rp0")
        self.wallet_balance.setObjectName("metricValue")
        self.wallet_rate = QLabel()
        self.wallet_rate.setObjectName("muted")
        balance_layout.addWidget(self.wallet_balance)
        balance_layout.addWidget(self.wallet_rate)
        layout.addWidget(balance_card)
        profile_card, profile_layout = self.card("Profil WhatsApp yang diwajibkan")
        self.worker_profile_preview = QLabel("Foto target belum tersedia.")
        self.worker_profile_preview.setAlignment(Qt.AlignCenter)
        self.worker_profile_preview.setMinimumHeight(140)
        profile_layout.addWidget(self.worker_profile_preview)
        self.required_profile_name = QLabel()
        self.required_profile_name.setObjectName("sectionTitle")
        profile_layout.addWidget(self.required_profile_name)
        profile_actions = QHBoxLayout()
        download_photo = QPushButton("Unduh foto")
        download_photo.clicked.connect(self.download_worker_profile_photo)
        profile_actions.addWidget(download_photo)
        copy_name = QPushButton("Salin nama")
        copy_name.clicked.connect(self.copy_required_profile_name)
        profile_actions.addWidget(copy_name)
        profile_layout.addLayout(profile_actions)
        self.profile_acknowledgement = QCheckBox(
            "Saya sudah memasang foto dan nama ini di profil WhatsApp."
        )
        profile_layout.addWidget(self.profile_acknowledgement)
        confirm_profile = QPushButton("Konfirmasi profil")
        confirm_profile.clicked.connect(self.acknowledge_worker_profile)
        profile_layout.addWidget(confirm_profile)
        layout.addWidget(profile_card)
        account_label = QLabel()
        with open_db() as connection:
            account = connection.execute(
                """
                SELECT payout_type, payout_provider, payout_account, payout_name
                FROM users WHERE id=?
                """,
                (self.user["id"],)
            ).fetchone()
        if account:
            account_label.setText(
                "Tujuan pencairan: "
                f"{account['payout_type']} {account['payout_provider']} · "
                f"{account['payout_account']} · {account['payout_name']}"
            )
        layout.addWidget(account_label)
        layout.addWidget(QLabel(
            "Withdraw diproses manual oleh owner. Status dibayar hanya "
            "diperbarui setelah transfer dilakukan di luar aplikasi. "
            f"Minimal withdraw Rp{MIN_WITHDRAWAL:,}."
        ))
        self.withdraw_button = QPushButton("Ajukan withdraw")
        self.withdraw_button.setObjectName("primaryButton")
        self.withdraw_button.clicked.connect(self.request_worker_withdrawal)
        layout.addWidget(self.withdraw_button)
        self.wallet_status = QLabel()
        layout.addWidget(self.wallet_status)
        self.wallet_table = QTableWidget(0, 4)
        self.wallet_table.setHorizontalHeaderLabels(
            ["Waktu", "Jenis", "Nominal", "Status"]
        )
        self.wallet_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.wallet_table, 1)
        self.add_page("Wallet", page)
        self.refresh_wallet()

    def refresh_wallet(self):
        if not hasattr(self, "wallet_table"):
            return
        try:
            with open_db() as connection:
                balance = worker_balance(connection, self.user["id"])
                rate_row = connection.execute(
                    "SELECT value FROM app_settings "
                    "WHERE key='worker_rate_per_message'"
                ).fetchone()
                affiliate_rate_row = connection.execute(
                    "SELECT value FROM app_settings "
                    "WHERE key='affiliate_rate_per_message'"
                ).fetchone()
                rows = connection.execute(
                    """
                    SELECT event_at, event_type, amount, state
                    FROM (
                        SELECT created_at AS event_at,
                               'Komisi pesan' AS event_type, amount,
                               'Dikreditkan' AS state, id AS sort_id
                        FROM worker_earnings WHERE user_id=?
                        UNION ALL
                        SELECT created_at AS event_at,
                               'Bonus afiliasi' AS event_type, amount,
                               'Dikreditkan' AS state, id AS sort_id
                        FROM affiliate_earnings WHERE user_id=?
                        UNION ALL
                        SELECT requested_at AS event_at,
                               'Withdraw' AS event_type, amount, status AS state,
                               id AS sort_id
                        FROM withdrawals WHERE user_id=?
                    )
                    ORDER BY event_at DESC, sort_id DESC LIMIT 300
                    """,
                    (self.user["id"], self.user["id"], self.user["id"])
                ).fetchall()
            rate = int(rate_row["value"]) if rate_row else 0
            affiliate_rate = (
                int(affiliate_rate_row["value"])
                if affiliate_rate_row else 0
            )
        except sqlite3.Error as error:
            self.wallet_status.setText(f"Gagal memuat saldo: {error}")
            return
        self.wallet_balance.setText(f"Rp{balance:,}")
        required_name = get_app_setting("worker_required_profile_name")
        photo_path = get_app_setting("worker_required_profile_photo")
        self.required_profile_name.setText(
            f"Nama WhatsApp: {required_name}"
            if required_name else "Owner belum menentukan nama profil."
        )
        profile_photo = QPixmap(photo_path) if photo_path else QPixmap()
        if profile_photo.isNull():
            self.worker_profile_preview.setPixmap(QPixmap())
            self.worker_profile_preview.setText("Foto target belum tersedia.")
        else:
            self.worker_profile_preview.setText("")
            self.worker_profile_preview.setPixmap(
                profile_photo.scaled(
                    130, 130, Qt.KeepAspectRatio, Qt.SmoothTransformation
                )
            )
        with open_db() as connection:
            profile_ack = connection.execute(
                "SELECT profile_acknowledged_at FROM users WHERE id=?",
                (self.user["id"],)
            ).fetchone()
        self.profile_acknowledgement.setChecked(
            bool(profile_ack and profile_ack["profile_acknowledged_at"])
        )
        self.wallet_rate.setText(
            f"Komisi pesan Rp{rate:,} · Bonus afiliasi Rp{affiliate_rate:,}"
        )
        self.withdraw_button.setEnabled(balance >= MIN_WITHDRAWAL)
        self.wallet_table.setRowCount(len(rows))
        statuses = {
            "PENDING": "Menunggu owner",
            "PAID": "Dibayar",
            "REJECTED": "Ditolak"
        }
        for row_index, row in enumerate(rows):
            values = (
                row["event_at"], row["event_type"],
                f"Rp{row['amount']:,}",
                statuses.get(row["state"], row["state"])
            )
            for column, value in enumerate(values):
                self.wallet_table.setItem(
                    row_index, column, QTableWidgetItem(str(value))
                )
        self.wallet_status.setText(
            f"{len(rows)} transaksi ditampilkan. Saldo tersedia "
            f"Rp{balance:,}. Komisi dihitung saat pesan diterima oleh WhatsApp, "
            "bukan bukti pesan sudah sampai atau dibaca penerima."
        )

    def build_affiliate_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel(
            "Bagikan kode referral Anda. Bonus hanya dihitung dari pesan "
            "sukses worker yang mendaftar menggunakan kode ini."
        ))
        code_card, code_layout = self.card("Kode referral Anda")
        code_row = QHBoxLayout()
        self.worker_referral_code = QLabel()
        self.worker_referral_code.setStyleSheet(
            "font-size:18pt;font-weight:750;letter-spacing:2px"
        )
        code_row.addWidget(self.worker_referral_code)
        code_row.addStretch()
        copy_code = QPushButton("Salin kode")
        copy_code.clicked.connect(self.copy_worker_referral_code)
        code_row.addWidget(copy_code)
        code_layout.addLayout(code_row)
        self.affiliate_rate_note = QLabel()
        self.affiliate_rate_note.setObjectName("muted")
        code_layout.addWidget(self.affiliate_rate_note)
        layout.addWidget(code_card)
        stats = QHBoxLayout()
        self.affiliate_team_count = QLabel("0")
        self.affiliate_sent_count = QLabel("0")
        self.affiliate_earned = QLabel("Rp0")
        for title, value in (
            ("Worker di tim", self.affiliate_team_count),
            ("Pesan sukses tim", self.affiliate_sent_count),
            ("Bonus afiliasi", self.affiliate_earned),
        ):
            card, card_layout = self.card(title)
            value.setObjectName("metricValue")
            card_layout.addWidget(value)
            stats.addWidget(card)
        layout.addLayout(stats)
        self.affiliate_team_table = QTableWidget(0, 4)
        self.affiliate_team_table.setHorizontalHeaderLabels(
            ["Nama worker", "Username", "Pesan sukses", "Bonus"]
        )
        self.affiliate_team_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.affiliate_team_table, 1)
        self.add_page("Affiliate", page)
        self.refresh_affiliate()

    def refresh_affiliate(self):
        if not hasattr(self, "affiliate_team_table"):
            return
        try:
            with open_db() as connection:
                user = connection.execute(
                    "SELECT referral_code FROM users WHERE id=? AND role='worker'",
                    (self.user["id"],)
                ).fetchone()
                rate_row = connection.execute(
                    "SELECT value FROM app_settings "
                    "WHERE key='affiliate_rate_per_message'"
                ).fetchone()
                team = connection.execute(
                    """
                    SELECT u.id, u.full_name, u.username,
                           (SELECT COUNT(*) FROM sends s
                            WHERE s.user_id=u.id
                              AND s.delivery_status='SUCCESS')
                               AS successful_messages,
                           (SELECT COALESCE(SUM(a.amount), 0)
                            FROM affiliate_earnings a
                            WHERE a.referred_worker_id=u.id) AS bonus
                    FROM users u
                    WHERE u.referred_by_user_id=? AND u.role='worker'
                    ORDER BY u.created_at DESC
                    """,
                    (self.user["id"],)
                ).fetchall()
                totals = connection.execute(
                    """
                    SELECT COUNT(DISTINCT referred_worker_id),
                           COALESCE(SUM(amount), 0)
                    FROM affiliate_earnings WHERE user_id=?
                    """,
                    (self.user["id"],)
                ).fetchone()
            affiliate_rate = int(rate_row["value"]) if rate_row else 0
        except sqlite3.Error as error:
            QMessageBox.critical(
                self, "Gagal memuat program afiliasi", str(error)
            )
            return
        self.worker_referral_code.setText(
            user["referral_code"] if user else "Belum tersedia"
        )
        self.affiliate_rate_note.setText(
            f"Bonus saat ini Rp{affiliate_rate:,} per pesan sukses dari tim."
        )
        self.affiliate_team_count.setText(str(totals[0]))
        self.affiliate_sent_count.setText(
            str(sum(row["successful_messages"] for row in team))
        )
        self.affiliate_earned.setText(f"Rp{totals[1]:,}")
        self.affiliate_team_table.setRowCount(len(team))
        for row_index, member in enumerate(team):
            values = (
                member["full_name"], member["username"],
                member["successful_messages"], f"Rp{member['bonus']:,}"
            )
            for column, value in enumerate(values):
                self.affiliate_team_table.setItem(
                    row_index, column, QTableWidgetItem(str(value or ""))
                )

    def copy_worker_referral_code(self):
        QApplication.clipboard().setText(self.worker_referral_code.text())
        QMessageBox.information(
            self, "Kode disalin", "Kode referral berhasil disalin."
        )

    def download_worker_profile_photo(self):
        source = get_app_setting("worker_required_profile_photo")
        if not source or not Path(source).is_file():
            QMessageBox.warning(
                self, "Foto belum tersedia",
                "Owner belum mengunggah foto profil target."
            )
            return
        source_path = Path(source)
        filename, _ = QFileDialog.getSaveFileName(
            self, "Simpan foto profil target",
            str(Path.home() / source_path.name),
            "Gambar (*.jpg *.jpeg *.png *.webp)"
        )
        if not filename:
            return
        target = Path(filename)
        if target.suffix.lower() != source_path.suffix.lower():
            target = target.with_suffix(source_path.suffix)
        try:
            shutil.copyfile(source_path, target)
        except OSError as error:
            QMessageBox.critical(
                self, "Gagal mengunduh foto", str(error)
            )
            return
        QMessageBox.information(
            self, "Foto disimpan", f"Foto tersimpan di:\n{target}"
        )

    def copy_required_profile_name(self):
        name = get_app_setting("worker_required_profile_name")
        if not name:
            QMessageBox.warning(
                self, "Nama belum tersedia",
                "Owner belum menentukan nama profil WhatsApp."
            )
            return
        QApplication.clipboard().setText(name)
        QMessageBox.information(
            self, "Nama disalin", "Nama profil WhatsApp berhasil disalin."
        )

    def acknowledge_worker_profile(self):
        if not self.profile_acknowledgement.isChecked():
            QMessageBox.warning(
                self, "Konfirmasi diperlukan",
                "Centang konfirmasi setelah memasang foto dan nama profil."
            )
            return
        name = get_app_setting("worker_required_profile_name")
        photo = get_app_setting("worker_required_profile_photo")
        if not name or not photo or not Path(photo).is_file():
            self.profile_acknowledgement.setChecked(False)
            QMessageBox.warning(
                self, "Aturan profil belum siap",
                "Tunggu owner menambahkan foto dan nama profil target."
            )
            return
        try:
            with open_db() as connection:
                connection.execute(
                    """
                    UPDATE users SET profile_acknowledged_at=?
                    WHERE id=? AND role='worker' AND active=1
                    """,
                    (
                        datetime.now().isoformat(timespec="seconds"),
                        self.user["id"]
                    )
                )
        except sqlite3.Error as error:
            QMessageBox.critical(
                self, "Gagal menyimpan konfirmasi", str(error)
            )
            return
        QMessageBox.information(
            self, "Konfirmasi disimpan",
            "Profil sudah dikonfirmasi. Pengiriman worker dapat dilanjutkan."
        )

    def request_worker_withdrawal(self):
        with open_db() as connection:
            balance = worker_balance(connection, self.user["id"])
        if balance < MIN_WITHDRAWAL:
            QMessageBox.information(
                self, "Saldo belum mencukupi",
                f"Minimal withdraw Rp{MIN_WITHDRAWAL:,}. "
                f"Saldo tersedia Rp{balance:,}."
            )
            return
        amount, accepted = QInputDialog.getInt(
            self, "Ajukan withdraw", "Nominal (rupiah):",
            MIN_WITHDRAWAL, MIN_WITHDRAWAL, balance, 1000
        )
        if not accepted:
            return
        if QMessageBox.question(
            self, "Konfirmasi withdraw",
            f"Ajukan withdraw Rp{amount:,}? Owner akan memeriksa dan "
            "melakukan pembayaran secara manual.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) != QMessageBox.Yes:
            return
        try:
            request_withdrawal(self.user["id"], amount)
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.critical(self, "Gagal mengajukan withdraw", str(error))
            return
        self.refresh_wallet()
        QMessageBox.information(
            self, "Pengajuan dicatat",
            "Pengajuan withdraw menunggu pemeriksaan owner."
        )

    def build_withdrawals_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel(
            "Periksa tujuan pencairan, lakukan transfer secara manual, "
            "lalu tandai pengajuan sebagai dibayar."
        ))
        refresh_button = QPushButton("Muat ulang pengajuan")
        refresh_button.clicked.connect(self.refresh_withdrawals)
        layout.addWidget(refresh_button)
        self.withdrawals_table = QTableWidget(0, 8)
        self.withdrawals_table.setHorizontalHeaderLabels([
            "Waktu", "Worker", "Nominal", "Jenis", "Penyedia",
            "Nomor tujuan", "Pemilik rekening", "Status / Aksi"
        ])
        self.withdrawals_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.withdrawals_table, 1)
        self.add_page("Withdrawals", page)
        self.refresh_withdrawals()

    def refresh_withdrawals(self):
        if not hasattr(self, "withdrawals_table"):
            return
        try:
            with open_db() as connection:
                rows = connection.execute(
                    """
                    SELECT w.id, w.requested_at, w.amount, w.status,
                           u.username, u.full_name, u.payout_type,
                           u.payout_provider, u.payout_account, u.payout_name
                    FROM withdrawals w
                    JOIN users u ON u.id=w.user_id
                    ORDER BY CASE w.status WHEN 'PENDING' THEN 0 ELSE 1 END,
                             w.id DESC
                    LIMIT 500
                    """
                ).fetchall()
        except sqlite3.Error as error:
            QMessageBox.critical(
                self, "Gagal memuat pengajuan withdraw", str(error)
            )
            return
        self.withdrawals_table.setRowCount(len(rows))
        statuses = {"PENDING": "Menunggu", "PAID": "Dibayar", "REJECTED": "Ditolak"}
        for row_index, row in enumerate(rows):
            values = (
                row["requested_at"],
                f"{row['full_name']} ({row['username']})",
                f"Rp{row['amount']:,}", row["payout_type"],
                row["payout_provider"], row["payout_account"],
                row["payout_name"]
            )
            for column, value in enumerate(values):
                self.withdrawals_table.setItem(
                    row_index, column, QTableWidgetItem(str(value or ""))
                )
            if row["status"] == "PENDING":
                actions = QWidget()
                action_layout = QHBoxLayout(actions)
                action_layout.setContentsMargins(2, 2, 2, 2)
                paid_button = QPushButton("Tandai dibayar")
                paid_button.clicked.connect(
                    lambda checked=False, wid=row["id"]:
                    self.process_withdrawal_dialog(wid, "PAID")
                )
                reject_button = QPushButton("Tolak")
                reject_button.clicked.connect(
                    lambda checked=False, wid=row["id"]:
                    self.process_withdrawal_dialog(wid, "REJECTED")
                )
                action_layout.addWidget(paid_button)
                action_layout.addWidget(reject_button)
                self.withdrawals_table.setCellWidget(row_index, 7, actions)
            else:
                self.withdrawals_table.setItem(
                    row_index, 7,
                    QTableWidgetItem(statuses.get(row["status"], row["status"]))
                )

    def process_withdrawal_dialog(self, withdrawal_id, status):
        if status == "PAID":
            message = (
                "Pastikan Anda sudah menyelesaikan transfer melalui bank "
                "atau e-wallet di luar aplikasi. Tandai sebagai dibayar?"
            )
            title = "Konfirmasi pembayaran"
        else:
            message = "Tolak pengajuan withdraw ini? Saldo worker akan tersedia kembali."
            title = "Tolak withdraw"
        if QMessageBox.question(
            self, title, message,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) != QMessageBox.Yes:
            return
        try:
            process_withdrawal(withdrawal_id, status)
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.critical(
                self, "Gagal memproses withdraw", str(error)
            )
            return
        self.refresh_withdrawals()
        self.refresh_users()

    def ensure_service(self):
        try:
            response = requests.get(BAILEYS_URL + "/health", timeout=2)
            if response.ok:
                return True
        except requests.RequestException:
            pass

        node = find_executable(
            ("node", "node.exe"),
            (r"C:\Program Files\nodejs\node.exe",)
        )
        if not node:
            QMessageBox.critical(
                self, "Node.js tidak ditemukan",
                "Pasang Node.js LTS atau tambahkan folder Node.js ke PATH."
            )
            return False
        if not SERVICE_PATH.is_file():
            QMessageBox.critical(
                self, "Service tidak ditemukan",
                f"File tidak ditemukan: {SERVICE_PATH}"
            )
            return False

        node_modules = ROOT / "node_modules"
        if not node_modules.is_dir():
            npm = find_executable(
                ("npm", "npm.cmd"),
                (r"C:\Program Files\nodejs\npm.cmd",)
            )
            if not npm:
                QMessageBox.critical(
                    self, "npm tidak ditemukan",
                    "npm tidak ditemukan. Pasang ulang Node.js LTS."
                )
                return False
            try:
                install = subprocess.run(
                    [npm, "install"],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                QMessageBox.critical(self, "Instalasi Baileys gagal", str(error))
                return False
            if install.returncode:
                QMessageBox.critical(
                    self,
                    "Instalasi Baileys gagal",
                    (install.stdout + "\n" + install.stderr)[-4000:]
                )
                return False

        try:
            log_handle = open(LOG_PATH, "a", encoding="utf-8")
            self.service_process = subprocess.Popen(
                [node, str(SERVICE_PATH)],
                cwd=str(ROOT),
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        except OSError as error:
            QMessageBox.critical(self, "Gagal menjalankan service", str(error))
            return False

        for _ in range(20):
            try:
                if requests.get(BAILEYS_URL + "/health", timeout=2).ok:
                    return True
            except requests.RequestException:
                time.sleep(0.5)

        QMessageBox.critical(
            self, "Service tidak merespons",
            f"Periksa log: {LOG_PATH}"
        )
        return False

    def add_account(self):
        if not self.ensure_service():
            return
        try:
            response = requests.post(
                BAILEYS_URL + "/accounts", json={}, timeout=15
            )
            data = response.json()
            if not response.ok:
                raise RuntimeError(data.get("error", response.text))
            if self.user["role"] == "worker":
                with open_db() as connection:
                    connection.execute(
                        """
                        INSERT INTO worker_accounts(user_id, account_id)
                        VALUES (?, ?)
                        """,
                        (self.user["id"], data["id"])
                    )
            self.refresh_sessions()
            self.connect_account(data["id"])
        except Exception as error:
            QMessageBox.critical(
                self, "Gagal menambah perangkat", str(error)
            )

    def disconnect_account(self, account_id):
        answer = QMessageBox.question(
            self,
            "Putuskan perangkat",
            f"Putuskan Akun {account_id} dan hapus pairing lokal? "
            "Untuk menyambungkannya lagi, pilih Tambah perangkat dan scan QR.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if answer != QMessageBox.Yes or not self.ensure_service():
            return
        try:
            response = requests.post(
                BAILEYS_URL + "/disconnect",
                json={"account_id": account_id},
                timeout=20
            )
            data = response.json()
            if not response.ok:
                raise RuntimeError(data.get("error", response.text))
            self.refresh_sessions()
        except Exception as error:
            QMessageBox.critical(
                self, "Gagal memutuskan perangkat", str(error)
            )

    def connect_account(self, account_id):
        if not self.ensure_service():
            return
        method, accepted = QInputDialog.getItem(
            self,
            f"Metode pairing akun {account_id}",
            "Pilih cara menghubungkan WhatsApp:",
            ["Kode QR", "Kode pairing"],
            0,
            False
        )
        if not accepted:
            return

        pairing_phone = ""
        if method == "Kode pairing":
            phone, accepted = QInputDialog.getText(
                self,
                "Nomor WhatsApp",
                "Masukkan nomor WhatsApp format internasional "
                "(contoh: 628123456789):"
            )
            if not accepted:
                return
            pairing_phone = normalize_phone(phone)
            if not pairing_phone:
                QMessageBox.warning(
                    self,
                    "Nomor tidak valid",
                    "Masukkan nomor WhatsApp internasional yang valid."
                )
                return

        try:
            if method == "Kode pairing":
                response = requests.post(
                    BAILEYS_URL + "/pairing-code",
                    json={
                        "account_id": account_id,
                        "phone": pairing_phone
                    },
                    timeout=30
                )
                result = response.json()
                if not response.ok or result.get("ok") is not True:
                    raise RuntimeError(
                        "Gagal meminta kode pairing: "
                        + str(result.get("error", response.text))
                    )

                dialog = QDialog(self)
                dialog.setWindowTitle(f"Kode pairing akun {account_id}")
                dialog_layout = QVBoxLayout(dialog)
                dialog_layout.addWidget(QLabel(
                    "Di WhatsApp, buka Perangkat tertaut → Tautkan perangkat "
                    "→ Tautkan dengan nomor telepon, lalu masukkan kode ini:"
                ))
                code_field = QLineEdit(result["code"])
                code_field.setReadOnly(True)
                code_field.selectAll()
                dialog_layout.addWidget(code_field)
                close_button = QPushButton("Tutup")
                close_button.clicked.connect(dialog.accept)
                dialog_layout.addWidget(close_button)
                dialog.exec()
                self.refresh_sessions()
                return

            response = requests.post(
                BAILEYS_URL + "/connect",
                json={"account_id": account_id},
                timeout=15
            )
            data = response.json()
            if not response.ok:
                raise RuntimeError(
                    "Gagal memulai koneksi QR: "
                    + str(data.get("error", response.text))
                )

            dialog = QDialog(self)
            dialog.setWindowTitle(f"Hubungkan akun {account_id}")
            dialog_layout = QVBoxLayout(dialog)
            image_label = QLabel("Menunggu QR dari WhatsApp…")
            image_label.setAlignment(Qt.AlignCenter)
            dialog_layout.addWidget(image_label)
            dialog_layout.addWidget(QLabel(
                "Pindai melalui WhatsApp → Perangkat tertaut → "
                "Tautkan perangkat."
            ))
            close_button = QPushButton("Tutup")
            close_button.clicked.connect(dialog.accept)
            dialog_layout.addWidget(close_button)

            timer = QTimer(dialog)

            def poll():
                try:
                    sessions = requests.get(
                        BAILEYS_URL + "/sessions", timeout=3
                    ).json()
                    session = next(
                        item for item in sessions
                        if item.get("id") == account_id
                    )
                    if session.get("status") == "CONNECTED":
                        image_label.setText(
                            f"Terhubung: {session.get('phone', '')}"
                        )
                        image_label.setPixmap(QPixmap())
                        timer.stop()
                    elif session.get("qr"):
                        image = qrcode.make(session["qr"])
                        buffer = __import__("io").BytesIO()
                        image.save(buffer, format="PNG")
                        pixmap = QPixmap()
                        pixmap.loadFromData(buffer.getvalue())
                        image_label.setText("")
                        image_label.setPixmap(
                            pixmap.scaled(
                                300, 300, Qt.KeepAspectRatio,
                                Qt.SmoothTransformation
                            )
                        )
                    elif session.get("error"):
                        image_label.setText(session["error"])
                except Exception as error:
                    image_label.setText(f"Gagal memeriksa sesi: {error}")

            timer.timeout.connect(poll)
            timer.start(1000)
            poll()
            dialog.exec()
            timer.stop()
            self.refresh_sessions()
        except Exception as error:
            QMessageBox.critical(
                self, "Gagal menghubungkan akun", str(error)
            )

    def refresh_sessions(self):
        try:
            response = requests.get(BAILEYS_URL + "/sessions", timeout=2)
            sessions = response.json() if response.ok else []
            if not isinstance(sessions, list):
                return
            visible_ids = visible_account_ids(self.user)
            if visible_ids is not None:
                sessions = [
                    session for session in sessions
                    if session.get("id") in visible_ids
                ]
            self.refresh_send_accounts(sessions)
            active_ids = {session.get("id") for session in sessions}
            for account_id in list(self.account_rows):
                if account_id not in active_ids:
                    widget = self.account_rows.pop(account_id)["widget"]
                    self.accounts_list.removeWidget(widget)
                    widget.deleteLater()

            connected = any(
                session.get("status") == "CONNECTED"
                for session in sessions
            )
            self.system_badge.setText(
                "●  System Online" if connected else "●  No device connected"
            )
            for session in sessions:
                account_id = session.get("id")
                if not isinstance(account_id, int):
                    continue
                if account_id not in self.account_rows:
                    widget = QWidget()
                    row = QHBoxLayout(widget)
                    label = QLabel()
                    label.setMinimumWidth(280)
                    connect = QPushButton("Hubungkan / pairing ulang")
                    connect.clicked.connect(
                        lambda checked=False, aid=account_id:
                        self.connect_account(aid)
                    )
                    disconnect = QPushButton("Putuskan")
                    disconnect.clicked.connect(
                        lambda checked=False, aid=account_id:
                        self.disconnect_account(aid)
                    )
                    row.addWidget(label, 1)
                    row.addWidget(connect)
                    row.addWidget(disconnect)
                    self.accounts_list.addWidget(widget)
                    self.account_rows[account_id] = {
                        "widget": widget,
                        "label": label,
                        "connect": connect,
                        "disconnect": disconnect
                    }

                controls = self.account_rows[account_id]
                status = session.get("status", "DISCONNECTED")
                phone = session.get("phone", "")
                error = session.get("error", "")
                controls["label"].setText(
                    f"Akun {account_id}: {status}"
                    + (f" (+{phone})" if phone else "")
                    + (
                        f" — {error}"
                        if error and status in ("DISCONNECTED", "RESTRICTED")
                        else ""
                    )
                )
                can_connect = status not in ("CONNECTED", "CONNECTING")
                controls["connect"].setEnabled(can_connect)
                controls["disconnect"].setEnabled(status != "DISCONNECTED")
        except requests.RequestException:
            self.system_badge.setText("●  Service Offline")
            for controls in self.account_rows.values():
                controls["label"].setText("Service offline — coba lagi sebentar")
        self.refresh_dashboard()

    def refresh_send_accounts(self, sessions):
        sessions = [
            session for session in sessions
            if isinstance(session.get("id"), int)
        ]
        connected_ids = {
            session["id"] for session in sessions
            if session.get("status") == "CONNECTED"
        }
        current_ids = {session["id"] for session in sessions}

        if self.selected_account_ids is None:
            self.selected_account_ids = set(connected_ids)
        else:
            checked_ids = {
                account_id for account_id, checkbox
                in self.send_account_checks.items()
                if checkbox.isChecked()
            }
            self.selected_account_ids.intersection_update(current_ids)
            self.selected_account_ids.update(checked_ids)
            new_ids = current_ids - self.known_send_account_ids
            self.selected_account_ids.update(new_ids & connected_ids)

        self.known_send_account_ids = current_ids
        while self.send_accounts_layout.count():
            item = self.send_accounts_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

        self.send_account_checks.clear()
        if not sessions:
            self.send_accounts_layout.addWidget(
                QLabel("Belum ada sesi WhatsApp. Tambahkan di menu Devices.")
            )
            return

        for session in sessions:
            account_id = session["id"]
            status = session.get("status", "DISCONNECTED")
            phone = session.get("phone") or "nomor belum tersedia"
            checkbox = QCheckBox(
                f"Sesi {account_id} · +{phone} · {status}"
            )
            checkbox.setEnabled(status == "CONNECTED")
            checkbox.setChecked(
                status == "CONNECTED"
                and account_id in self.selected_account_ids
            )
            checkbox.toggled.connect(
                lambda checked, aid=account_id:
                self.on_send_account_toggled(aid, checked)
            )
            self.send_accounts_layout.addWidget(checkbox)
            self.send_account_checks[account_id] = checkbox

    def on_send_account_toggled(self, account_id, checked):
        if self.selected_account_ids is None:
            self.selected_account_ids = set()
        if checked:
            self.selected_account_ids.add(account_id)
        else:
            self.selected_account_ids.discard(account_id)

    def select_all_send_accounts(self):
        for checkbox in self.send_account_checks.values():
            if checkbox.isEnabled():
                checkbox.setChecked(True)

    def clear_send_account_selection(self):
        for checkbox in self.send_account_checks.values():
            checkbox.setChecked(False)

    def refresh_database_choices(self):
        with open_db() as connection:
            databases = connection.execute(
                "SELECT id, name FROM contact_databases ORDER BY name COLLATE NOCASE"
            ).fetchall()

        if hasattr(self, "contact_database_filter"):
            selected = self.contact_database_filter.currentData()
            self.contact_database_filter.blockSignals(True)
            self.contact_database_filter.clear()
            self.contact_database_filter.addItem("Semua database", None)
            for database in databases:
                self.contact_database_filter.addItem(
                    database["name"], database["id"]
                )
            index = self.contact_database_filter.findData(selected)
            self.contact_database_filter.setCurrentIndex(max(index, 0))
            self.contact_database_filter.blockSignals(False)

        for attribute in ("template_database_choice", "send_database_choice"):
            if not hasattr(self, attribute):
                continue
            choice = getattr(self, attribute)
            selected = choice.currentData()
            choice.blockSignals(True)
            choice.clear()
            for database in databases:
                choice.addItem(database["name"], database["id"])
            index = choice.findData(selected)
            choice.setCurrentIndex(max(index, 0) if choice.count() else -1)
            choice.blockSignals(False)

        if hasattr(self, "send_template_status"):
            self.update_send_template_status()

    def choose_import_database(self):
        with open_db() as connection:
            names = [
                row["name"] for row in connection.execute(
                    "SELECT name FROM contact_databases ORDER BY name COLLATE NOCASE"
                ).fetchall()
            ]
        create_option = "Buat database baru..."
        if names:
            options = names + [create_option]
            selected, accepted = QInputDialog.getItem(
                self, "Pilih database tujuan", "Simpan nomor ke:", options,
                0, False
            )
            if not accepted:
                return None
            if selected != create_option:
                with open_db() as connection:
                    row = connection.execute(
                        "SELECT id FROM contact_databases WHERE name=?",
                        (selected,)
                    ).fetchone()
                return row["id"] if row else None

        name, accepted = QInputDialog.getText(
            self, "Buat database", "Nama database baru:"
        )
        name = name.strip()
        if not accepted or not name:
            return None
        try:
            with open_db() as connection:
                connection.execute(
                    "INSERT OR IGNORE INTO contact_databases(name) VALUES (?)",
                    (name,)
                )
                row = connection.execute(
                    "SELECT id FROM contact_databases WHERE name=?",
                    (name,)
                ).fetchone()
            self.refresh_database_choices()
            return row["id"]
        except sqlite3.Error as error:
            QMessageBox.critical(self, "Gagal membuat database", str(error))
            return None

    def import_contacts(self):
        filename, _ = QFileDialog.getOpenFileName(
            self, "Pilih kontak", "", "Kontak (*.csv *.txt)"
        )
        if not filename:
            return
        try:
            if filename.lower().endswith(".csv"):
                with open(filename, encoding="utf-8-sig", newline="") as file:
                    rows = list(csv.reader(file))
            else:
                with open(filename, encoding="utf-8-sig") as file:
                    rows = [[line.strip()] for line in file if line.strip()]
        except (OSError, UnicodeError) as error:
            QMessageBox.critical(self, "Gagal membaca kontak", str(error))
            return

        database_id = self.choose_import_database()
        if database_id is None:
            return

        added = 0
        with open_db() as connection:
            for row in rows:
                if not row:
                    continue
                phone = normalize_phone(row[0])
                if not phone:
                    continue
                name = row[1].strip() if len(row) > 1 else ""
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO contacts(database_id, phone, name)
                    VALUES (?, ?, ?)
                    """,
                    (database_id, phone, name)
                )
                added += cursor.rowcount
        self.refresh_database_choices()
        self.refresh_contacts()
        QMessageBox.information(self, "Impor selesai", f"{added} kontak ditambahkan.")

    def refresh_contacts(self, _index=None):
        if not hasattr(self, "contacts_table"):
            return
        database_id = self.contact_database_filter.currentData()
        with open_db() as connection:
            if database_id is None:
                rows = connection.execute(
                    """
                    SELECT c.name, c.phone, d.name AS database_name
                    FROM contacts c
                    JOIN contact_databases d ON d.id=c.database_id
                    ORDER BY d.name COLLATE NOCASE, c.id
                    """
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT c.name, c.phone, d.name AS database_name
                    FROM contacts c
                    JOIN contact_databases d ON d.id=c.database_id
                    WHERE c.database_id=?
                    ORDER BY c.id
                    """,
                    (database_id,)
                ).fetchall()
        self.contacts_table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            self.contacts_table.setItem(
                row_index, 0, QTableWidgetItem(row["name"])
            )
            self.contacts_table.setItem(
                row_index, 1, QTableWidgetItem("+" + row["phone"])
            )
            self.contacts_table.setItem(
                row_index, 2, QTableWidgetItem(row["database_name"])
            )

    def save_template(self):
        name = self.template_name.text().strip()
        body = self.template_body.toPlainText().strip()
        database_id = self.template_database_choice.currentData()
        if not name or not body:
            QMessageBox.warning(self, "Template kosong", "Isi nama dan pesan template.")
            return
        if database_id is None:
            QMessageBox.warning(
                self, "Pilih database", "Buat atau pilih database terlebih dahulu."
            )
            return
        try:
            with open_db() as connection:
                database = connection.execute(
                    "SELECT template_id FROM contact_databases WHERE id=?",
                    (database_id,)
                ).fetchone()
                if database is None:
                    QMessageBox.warning(
                        self, "Database tidak ditemukan",
                        "Pilih database yang masih tersedia."
                    )
                    return
                template_id = database["template_id"]
                if template_id is None:
                    cursor = connection.execute(
                        "INSERT INTO templates(name, body) VALUES (?, ?)",
                        (name, body)
                    )
                    template_id = cursor.lastrowid
                    connection.execute(
                        "UPDATE contact_databases SET template_id=? WHERE id=?",
                        (template_id, database_id)
                    )
                else:
                    connection.execute(
                        "UPDATE templates SET name=?, body=? WHERE id=?",
                        (name, body, template_id)
                    )
        except sqlite3.Error as error:
            QMessageBox.critical(self, "Gagal menyimpan template", str(error))
            return
        self.refresh_templates()
        QMessageBox.information(
            self, "Template terhubung",
            f"Template '{name}' sekarang terhubung ke database yang dipilih."
        )

    def refresh_templates(self):
        if not hasattr(self, "templates_table"):
            return
        with open_db() as connection:
            rows = connection.execute(
                "SELECT id, name, body FROM templates ORDER BY id DESC"
            ).fetchall()
        self.templates_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            name_item = QTableWidgetItem(row["name"])
            name_item.setData(Qt.UserRole, row["id"])
            self.templates_table.setItem(index, 0, name_item)
            self.templates_table.setItem(index, 1, QTableWidgetItem(row["body"]))
        self.load_database_template()

    def select_template(self, row, column):
        name_item = self.templates_table.item(row, 0)
        body_item = self.templates_table.item(row, 1)
        if name_item and body_item:
            self.template_name.setText(name_item.text())
            self.template_body.setPlainText(body_item.text())

    def load_database_template(self, _index=None):
        if not hasattr(self, "template_database_choice"):
            return
        database_id = self.template_database_choice.currentData()
        template = None
        if database_id is not None:
            with open_db() as connection:
                template = connection.execute(
                    """
                    SELECT t.name, t.body
                    FROM contact_databases d
                    LEFT JOIN templates t ON t.id=d.template_id
                    WHERE d.id=?
                    """,
                    (database_id,)
                ).fetchone()
        if template and template["name"]:
            self.template_name.setText(template["name"])
            self.template_body.setPlainText(template["body"])
        else:
            self.template_name.setText("Info produk")
            self.template_body.clear()
        self.update_send_template_status()

    def update_send_template_status(self, _index=None):
        if not hasattr(self, "send_template_status"):
            return
        database_id = self.send_database_choice.currentData()
        template_name = None
        if database_id is not None:
            with open_db() as connection:
                row = connection.execute(
                    """
                    SELECT t.name
                    FROM contact_databases d
                    LEFT JOIN templates t ON t.id=d.template_id
                    WHERE d.id=?
                    """,
                    (database_id,)
                ).fetchone()
            if row:
                template_name = row["name"]
        self.send_template_status.setText(
            f"Template otomatis: {template_name}"
            if template_name else "Template belum diatur untuk DB ini."
        )

    def start_sending(self):
        if any(worker.isRunning() for worker in self.workers):
            QMessageBox.warning(self, "Antrean berjalan", "Hentikan antrean yang sedang berjalan dahulu.")
            return
        if self.user["role"] == "worker":
            with open_db() as connection:
                profile = connection.execute(
                    """
                    SELECT profile_acknowledged_at FROM users
                    WHERE id=? AND role='worker' AND active=1
                    """,
                    (self.user["id"],)
                ).fetchone()
            name = get_app_setting("worker_required_profile_name")
            photo = get_app_setting("worker_required_profile_photo")
            if (
                not name or not photo or not Path(photo).is_file()
                or not profile or not profile["profile_acknowledged_at"]
            ):
                QMessageBox.warning(
                    self, "Profil WhatsApp perlu dikonfirmasi",
                    "Sebelum mengirim, pasang foto dan nama WhatsApp dari "
                    "menu Wallet lalu konfirmasikan profil Anda."
                )
                self.show_page("Wallet")
                return
        if not self.ensure_service():
            return

        database_id = self.send_database_choice.currentData()
        if database_id is None:
            QMessageBox.warning(
                self, "Pilih database", "Pilih database kontak untuk blast."
            )
            return

        with open_db() as connection:
            database = connection.execute(
                """
                SELECT d.name AS database_name, t.name AS template_name,
                       t.body AS template_body
                FROM contact_databases d
                LEFT JOIN templates t ON t.id=d.template_id
                WHERE d.id=?
                """,
                (database_id,)
            ).fetchone()
        if not database or not database["template_body"]:
            QMessageBox.warning(
                self,
                "Template belum diatur",
                "Hubungkan satu template ke database ini melalui tab Templates."
            )
            return
        message_template = database["template_body"]

        try:
            sessions = requests.get(BAILEYS_URL + "/sessions", timeout=5).json()
        except (requests.RequestException, ValueError) as error:
            QMessageBox.critical(self, "Gagal membaca sesi", str(error))
            return

        online = {
            session["id"]: session.get("phone", "")
            for session in sessions
            if session.get("status") == "CONNECTED"
        }
        visible_ids = visible_account_ids(self.user)
        if visible_ids is not None:
            online = {
                account_id: phone for account_id, phone in online.items()
                if account_id in visible_ids
            }
        selected_ids = {
            account_id for account_id, checkbox
            in self.send_account_checks.items()
            if checkbox.isChecked()
        }
        selected_online = {
            account_id: phone for account_id, phone in online.items()
            if account_id in selected_ids
        }
        if not selected_online:
            QMessageBox.warning(
                self,
                "Pilih sesi pengirim",
                "Pilih minimal satu sesi WhatsApp yang berstatus CONNECTED."
            )
            return

        with open_db() as connection:
            contacts = [
                dict(row) for row in connection.execute(
                    """
                    SELECT c.phone, c.name FROM contacts c
                    WHERE c.database_id=?
                      AND NOT EXISTS (
                        SELECT 1 FROM sends s
                        WHERE s.database_id=c.database_id
                          AND s.phone=c.phone
                          AND (s.delivery_status IN (
                            'SUCCESS', 'PENDING', 'PERLU_DICEK', 'UNTRACKED'
                          ) OR s.status = 'PERLU_DICEK')
                    )
                    ORDER BY c.id
                    """,
                    (database_id,)
                ).fetchall()
            ]

        if not contacts:
            QMessageBox.information(self, "Antrean kosong", "Tidak ada kontak yang menunggu.")
            return

        answer = QMessageBox.question(
            self,
            "Mulai pengiriman otomatis",
            f"Database: {database['database_name']}\n"
            f"Template: {database['template_name']}\n"
            f"Kirim ke {len(contacts)} kontak melalui {len(selected_online)} "
            f"sesi terpilih dengan jeda {self.send_delay.value():g} detik "
            "antar pesan per sesi?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if answer != QMessageBox.Yes:
            return

        self.stop_event = threading.Event()
        self.workers = []
        account_ids = list(selected_online)
        for offset, account_id in enumerate(account_ids):
            assigned = contacts[offset::len(selected_online)]
            worker = SendWorker(
                account_id, selected_online[account_id], assigned,
                message_template, self.stop_event, self.send_delay.value(),
                database_id, self.user["id"]
            )
            worker.update.connect(self.on_send_update)
            self.workers.append(worker)

        self.progress.setMaximum(len(contacts))
        self.progress.setValue(0)
        self.progress_seen = 0
        self.send_status.clear()
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        for worker in self.workers:
            worker.finished.connect(self.check_workers_finished)
            worker.start()

    def stop_sending(self):
        self.stop_event.set()
        self.stop_button.setEnabled(False)
        self.send_status.appendPlainText("Menghentikan antrean setelah pesan yang sedang diproses selesai…")

    def on_send_update(self, account_id, contact, result):
        self.progress_seen += 1
        self.progress.setValue(self.progress_seen)
        self.send_status.appendPlainText(
            f"Akun {account_id} → {contact}: {result}"
        )
        self.refresh_history()
        if self.user["role"] == "worker":
            self.refresh_wallet()
            self.refresh_affiliate()
            self.refresh_dashboard()

    def check_workers_finished(self):
        if not any(worker.isRunning() for worker in self.workers):
            self.start_button.setEnabled(True)
            self.stop_button.setEnabled(False)
            self.refresh_all()
            self.send_status.appendPlainText("Antrean selesai atau dihentikan.")

    def refresh_history(self):
        if not hasattr(self, "history_table"):
            return
        try:
            status_filter = (
                self.history_filter.currentData()
                if hasattr(self, "history_filter")
                else ""
            )
            filters = []
            parameters = []
            if status_filter:
                filters.append("delivery_status=?")
                parameters.append(status_filter)
            if self.user["role"] == "worker":
                filters.append("user_id=?")
                parameters.append(self.user["id"])
            where_clause = (
                " WHERE " + " AND ".join(filters) if filters else ""
            )
            with open_db() as connection:
                rows = connection.execute(
                    "SELECT * FROM sends" + where_clause
                    + " ORDER BY id DESC LIMIT 500",
                    parameters
                ).fetchall()
        except sqlite3.Error as error:
            self.history_table.setRowCount(0)
            self.history_status.setText(f"Gagal memuat riwayat: {error}")
            return
        self.history_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            values = (
                row["created_at"], row["account_id"],
                "+" + row["sender_phone"] if row["sender_phone"] else "",
                row["name"], "+" + row["phone"], row["status"],
                row["delivery_status"],
                row["delivery_detail"] or row["detail"]
            )
            for column, value in enumerate(values):
                self.history_table.setItem(
                    index, column, QTableWidgetItem(str(value or ""))
                )
        self.history_status.setText(
            f"{len(rows)} riwayat ditampilkan (maksimum 500). "
            f"Database: {DB_PATH}"
        )

    def sync_delivery_statuses(self):
        try:
            response = requests.get(
                BAILEYS_URL + "/delivery-status",
                params={"after": self.delivery_sequence},
                timeout=2
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Format status pengiriman tidak valid.")
            updates = payload.get("updates")
            sequence = payload.get("sequence")
            if (
                not isinstance(updates, list) or
                type(sequence) is not int
            ):
                raise ValueError("Format status pengiriman tidak valid.")
        except requests.HTTPError as error:
            if error.response is not None and error.response.status_code == 404:
                if hasattr(self, "history_status"):
                    self.history_status.setText(
                        "Bridge lama: perbarui baileys_service.js untuk membaca centang."
                    )
            return
        except (requests.RequestException, ValueError):
            return

        now = datetime.now().isoformat(timespec="seconds")
        changed = False
        processed_sequence = sequence
        try:
            with open_db() as connection:
                for update in updates:
                    account_id = update.get("account_id")
                    message_id = update.get("message_id")
                    status = update.get("status")
                    if not account_id or not message_id:
                        continue

                    if status in ("SUCCESS", "FAILED"):
                        exists = connection.execute(
                            """
                            SELECT 1 FROM sends
                            WHERE account_id=? AND message_id=?
                            LIMIT 1
                            """,
                            (account_id, message_id)
                        ).fetchone()
                        if not exists:
                            processed_sequence = min(
                                processed_sequence,
                                max(0, update.get("sequence", 1) - 1)
                            )
                            break

                    if status == "SUCCESS":
                        cursor = connection.execute(
                            """
                            UPDATE sends
                            SET delivery_status='SUCCESS',
                                delivery_detail=?,
                                delivery_updated_at=?
                            WHERE account_id=? AND message_id=?
                              AND (
                                  delivery_status != 'SUCCESS'
                                  OR delivery_detail != ?
                              )
                            """,
                            (
                                "Tanda centang terdeteksi dari WhatsApp.",
                                now, account_id, message_id,
                                "Tanda centang terdeteksi dari WhatsApp."
                            )
                        )
                        changed = changed or cursor.rowcount > 0
                    elif status == "FAILED":
                        cursor = connection.execute(
                            """
                            UPDATE sends
                            SET delivery_status='FAILED',
                                delivery_detail=?,
                                delivery_updated_at=?
                            WHERE account_id=? AND message_id=?
                              AND delivery_status != 'SUCCESS'
                              AND (
                                  delivery_status != 'FAILED'
                                  OR delivery_detail != ?
                              )
                            """,
                            (
                                update.get("detail")
                                or "WhatsApp melaporkan pesan gagal.",
                                now, account_id, message_id,
                                update.get("detail")
                                or "WhatsApp melaporkan pesan gagal."
                            )
                        )
                        changed = changed or cursor.rowcount > 0

            self.delivery_sequence = max(
                self.delivery_sequence, processed_sequence
            )
        except sqlite3.Error as error:
            if hasattr(self, "history_status"):
                self.history_status.setText(
                    f"Gagal memperbarui status WhatsApp: {error}"
                )
            return

        if changed:
            self.refresh_history()
            self.refresh_dashboard()

    def export_report_csv(self):
        self.sync_delivery_statuses()
        filename, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Ekspor laporan",
            str(DATA / f"laporan_pengiriman_{datetime.now():%Y%m%d_%H%M%S}.csv"),
            "CSV untuk Excel (*.csv);;Teks biasa (*.txt)"
        )
        if not filename:
            return
        is_text = (
            selected_filter.startswith("Teks biasa")
            or filename.lower().endswith(".txt")
        )
        extension = ".txt" if is_text else ".csv"
        if Path(filename).suffix.lower() != extension:
            filename = str(Path(filename).with_suffix(extension))

        try:
            with open_db() as connection:
                if self.user["role"] == "worker":
                    rows = connection.execute(
                        """
                        SELECT * FROM sends WHERE user_id=?
                        ORDER BY account_id, created_at, id
                        """,
                        (self.user["id"],)
                    ).fetchall()
                else:
                    rows = connection.execute(
                        "SELECT * FROM sends ORDER BY account_id, created_at, id"
                    ).fetchall()

            report_rows = []
            for row in rows:
                try:
                    sent_at = datetime.fromisoformat(row["created_at"])
                    date_text = sent_at.strftime("%d/%m/%Y %H:%M:%S")
                except (TypeError, ValueError):
                    date_text = str(row["created_at"] or "")
                status_text = (
                    "Terkirim"
                    if row["delivery_status"] == "SUCCESS"
                    else "Gagal"
                    if row["delivery_status"] == "FAILED"
                    else "Perlu dicek"
                )
                report_rows.append((
                    str(row["account_id"]),
                    "+" + row["sender_phone"] if row["sender_phone"] else "",
                    date_text,
                    "+" + row["phone"],
                    status_text
                ))

            if is_text:
                with open(filename, "w", encoding="utf-8-sig", newline="\n") as file:
                    file.write("LAPORAN PENGIRIMAN PESAN\n")
                    file.write(f"Diekspor: {datetime.now():%d/%m/%Y %H:%M:%S}\n")
                    file.write("=" * 72 + "\n\n")
                    for index, values in enumerate(report_rows, start=1):
                        session_id, sender, sent_at, target, status = values
                        file.write(
                            f"Data ke-{index}\n"
                            f"ID SESI       : {session_id}\n"
                            f"NOMOR PENGIRIM: {sender}\n"
                            f"TANGGAL/WAKTU : {sent_at}\n"
                            f"NOMOR TARGET  : {target}\n"
                            f"STATUS        : {status}\n"
                            f"{'-' * 40}\n"
                        )
            else:
                def excel_text(value):
                    escaped = str(value).replace('"', '""')
                    return f'="{escaped}"'

                with open(filename, "w", newline="", encoding="utf-8-sig") as file:
                    writer = csv.writer(file, delimiter=";")
                    writer.writerow([
                        "ID SESI", "NOMOR PENGIRIM",
                        "TANGGAL/TAHUN/BULAN", "NOMOR TARGET", "STATUS"
                    ])
                    for session_id, sender, sent_at, target, status in report_rows:
                        writer.writerow([
                            session_id,
                            excel_text(sender) if sender else "",
                            excel_text(sent_at),
                            excel_text(target),
                            status
                        ])
        except (OSError, sqlite3.Error, csv.Error) as error:
            QMessageBox.critical(
                self, "Ekspor laporan gagal", str(error)
            )
            return

        QMessageBox.information(
            self, "Ekspor selesai", f"Laporan CSV tersimpan di:\n{filename}"
        )

    def clear_database(self):
        if any(worker.isRunning() for worker in self.workers):
            QMessageBox.warning(
                self,
                "Antrean masih berjalan",
                "Hentikan dan tunggu antrean selesai sebelum menghapus database."
            )
            return

        answer = QMessageBox.warning(
            self,
            "Hapus seluruh database",
            "Tindakan ini menghapus SEMUA kontak, template, dan riwayat "
            "pengiriman. Data tidak dapat dipulihkan. Sesi/QR WhatsApp tidak "
            "dihapus. Lanjutkan?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if answer != QMessageBox.Yes:
            return

        try:
            with open_db() as connection:
                financial_records = connection.execute(
                    """
                    SELECT EXISTS(SELECT 1 FROM worker_earnings)
                        OR EXISTS(SELECT 1 FROM withdrawals)
                    """
                ).fetchone()[0]
                if financial_records:
                    QMessageBox.warning(
                        self,
                        "Catatan saldo worker tersimpan",
                        "Riwayat pesan tidak dapat dihapus selama catatan "
                        "komisi atau withdraw masih ada. Selesaikan dan "
                        "arsipkan catatan keuangan terlebih dahulu."
                    )
                    return
                connection.execute("DELETE FROM sends")
                connection.execute("DELETE FROM templates")
                connection.execute("DELETE FROM contacts")
                connection.execute(
                    "UPDATE contact_databases SET template_id=NULL"
                )
            self.refresh_all()
            QMessageBox.information(
                self,
                "Database dihapus",
                "Semua kontak, template, dan riwayat telah dihapus. "
                "Nama kelompok database dan sesi WhatsApp tetap tersimpan."
            )
        except sqlite3.Error as error:
            QMessageBox.critical(
                self, "Gagal menghapus database", str(error)
            )

    def refresh_all(self):
        self.refresh_sessions()
        self.refresh_database_choices()
        self.refresh_contacts()
        self.refresh_templates()
        self.refresh_history()
        self.refresh_dashboard()
        if hasattr(self, "wallet_table"):
            self.refresh_wallet()
        if hasattr(self, "withdrawals_table"):
            self.refresh_withdrawals()
        if hasattr(self, "users_table"):
            self.refresh_users()

    def closeEvent(self, event):
        if any(worker.isRunning() for worker in self.workers):
            self.stop_event.set()
            QMessageBox.information(
                self,
                "Menghentikan antrean",
                "Permintaan yang sedang berjalan akan diselesaikan. "
                "Tutup aplikasi lagi setelah worker selesai."
            )
            event.ignore()
            return
        if hasattr(self, "status_timer"):
            self.status_timer.stop()
        if hasattr(self, "delivery_timer"):
            self.delivery_timer.stop()
        if self.service_process and self.service_process.poll() is None:
            self.service_process.terminate()
        event.accept()


if __name__ == "__main__":
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "LuanyiBlast.Desktop"
        )
    app = QApplication(sys.argv)
    app.setApplicationName("Luanyi Blast")
    app_icon = QIcon(str(LOGO_PATH))
    if not app_icon.isNull():
        app.setWindowIcon(app_icon)
    initialize_db()
    while True:
        login = LoginDialog()
        if login.exec() != QDialog.Accepted:
            break
        window = App(login.user)
        window.show()
        app.exec()
        if not window.logout_requested:
            break
    sys.exit(0)