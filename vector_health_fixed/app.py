import os
import re
from flask import Flask, render_template, request, redirect, url_for, flash, session
import psycopg2
from psycopg2.extras import RealDictCursor
from datetime import datetime, timedelta, time
from functools import wraps
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv('FLASK_SECRET') or os.urandom(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax')

# Учебные демонстрационные учётные записи. Пациент входит без пароля;
# пароли врача и администратора можно переопределить через переменные окружения.
DEMO_PASSWORDS = {
    'admin': os.getenv('DEMO_ADMIN_PASSWORD', 'admin123'),
    'doctor': os.getenv('DEMO_DOCTOR_PASSWORD', 'doctor123'),
}
DEMO_ROLES = ('patient', 'doctor', 'admin')

def role_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get('role'):
                return redirect(url_for('login', next=request.path))
            if session.get('role') not in roles:
                flash('⛔ У вашей демонстрационной роли нет доступа к этой странице.')
                return redirect(url_for('home_for_role'))
            return view(*args, **kwargs)
        return wrapped
    return decorator

@app.context_processor
def inject_demo_user():
    return {'demo_role': session.get('role')}


DB_CONFIG = {
    "dbname":   os.getenv('DB_NAME', 'Vector_of_Health'),
    "user":     os.getenv('DB_USER', 'postgres'),
    "password": os.getenv('DB_PASSWORD', '12345'),
    "host":     os.getenv('DB_HOST', '127.0.0.1'),
    "port":     os.getenv('DB_PORT', '5433'),
}

WORK_START = 8
WORK_END   = 22
CANCEL_HOURS_BEFORE = 2
DOCTOR_RESCHEDULE_HOURS = 24
ALLOWED_DURATIONS = (30, 45, 60)
REMINDER_HOURS_BEFORE = 2
CONSENT_VERSION = os.getenv('CONSENT_VERSION', 'v1.0')


def get_db():
    return psycopg2.connect(**DB_CONFIG, cursor_factory=RealDictCursor)


def db_now(cur):
    cur.execute("SELECT NOW() AS now")
    now = cur.fetchone()['now']
    return now.replace(tzinfo=None)


def normalize_phone(value):
    """Normalize a phone number consistently for lookup and ownership checks."""
    if not value:
        return None
    digits = re.sub(r'\D', '', value)
    return ('+' + digits) if digits else None


ACTIVE_APPOINTMENT_STATUSES = ('Запланирован', 'Подтверждён', 'Подтвержден')
CANCELLED_STATUSES = ('Отмена', 'Отменена', 'Отменён', 'Отменен')
COMPLETED_STATUSES = ('Завершён', 'Завершен', 'Завершена')


def ensure_schema():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_name='service' AND column_name='duration')
                   AND NOT EXISTS (SELECT 1 FROM information_schema.columns
                                   WHERE table_name='service' AND column_name='duration_min') THEN
                    ALTER TABLE service RENAME COLUMN duration TO duration_min;
                ELSIF NOT EXISTS (SELECT 1 FROM information_schema.columns
                                  WHERE table_name='service' AND column_name='duration_min') THEN
                    ALTER TABLE service ADD COLUMN duration_min INT DEFAULT 30;
                END IF;

                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                               WHERE table_name='slot' AND column_name='cabinet') THEN
                    ALTER TABLE slot ADD COLUMN cabinet VARCHAR(20) DEFAULT '101';
                END IF;

                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                               WHERE table_name='appointment' AND column_name='cancelled_at') THEN
                    ALTER TABLE appointment ADD COLUMN cancelled_at TIMESTAMP;
                END IF;

                -- Б4: уникальность номера полиса (не ломаем запуск при дубликатах)
                IF NOT EXISTS (SELECT 1 FROM pg_constraint
                               WHERE conname = 'uniq_patient_policy') THEN
                    BEGIN
                        ALTER TABLE patient ADD CONSTRAINT uniq_patient_policy
                            UNIQUE (policy_number);
                    EXCEPTION
                        WHEN duplicate_table THEN NULL;
                        WHEN unique_violation THEN
                            RAISE NOTICE 'uniq_patient_policy не создан: есть дубликаты policy_number';
                    END;
                END IF;
            END $$;
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS medical_record (
                id_medical_record BIGSERIAL PRIMARY KEY,
                id_appointment BIGINT NOT NULL UNIQUE,
                diagnosis TEXT NOT NULL,
                recommendations TEXT,
                created_at TIMESTAMP NOT NULL DEFAULT NOW()
            )
        """)
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        raise RuntimeError(f'Ошибка проверки/подготовки схемы PostgreSQL: {e}') from e


def ensure_indexes():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_slot_doctor_date_status
                ON slot (id_doctor, slot_date, status);
            CREATE INDEX IF NOT EXISTS idx_slot_date_status
                ON slot (slot_date, status);
            CREATE INDEX IF NOT EXISTS idx_appointment_patient
                ON appointment (id_patient, status);
            CREATE INDEX IF NOT EXISTS idx_appointment_doctor
                ON appointment (id_doctor);
            CREATE INDEX IF NOT EXISTS idx_audit_record
                ON audit_log (table_name, record_id, action_date DESC);
            CREATE UNIQUE INDEX IF NOT EXISTS uq_patient_phone
                ON patient (phone) WHERE phone IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS uq_patient_email
                ON patient (email) WHERE email IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS uq_appointment_active_slot
                ON appointment (id_slot)
                WHERE status NOT IN ('Отмена', 'Отменена', 'Отменён', 'Отменен');
        """)
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        raise RuntimeError(f'Ошибка создания индексов PostgreSQL: {e}') from e


def log_and_notify(cur, action, table, rec_id, details,
                   id_patient=None, app_id=None, sms_text=None):
    """Write audit and queue notification using the existing DB column names.

    app_id is retained in the function signature for compatibility with callers;
    the current notification table does not contain an appointment column.
    """
    ip = request.remote_addr or '127.0.0.1'
    cur.execute("SAVEPOINT audit_sp")
    try:
        cur.execute(
            "INSERT INTO audit_log (audit, table_name, record_id, action_date, details) "
            "VALUES (%s, %s, %s, NOW(), %s)",
            (action, table, rec_id, f"[IP: {ip}] {details}")
        )
        cur.execute("RELEASE SAVEPOINT audit_sp")
    except Exception as e:
        cur.execute("ROLLBACK TO SAVEPOINT audit_sp")
        cur.execute("RELEASE SAVEPOINT audit_sp")
        print("audit_log warning:", e)

    if id_patient and sms_text:
        cur.execute("SAVEPOINT notification_sp")
        try:
            cur.execute(
                "INSERT INTO notification "
                "(id_patient, notification_type, message, created_at, sent_at, status) "
                "VALUES (%s, 'SMS', %s, NOW(), NULL, 'Ожидает')",
                (id_patient, sms_text)
            )
            cur.execute("RELEASE SAVEPOINT notification_sp")
        except Exception as e:
            cur.execute("ROLLBACK TO SAVEPOINT notification_sp")
            cur.execute("RELEASE SAVEPOINT notification_sp")
            print("notification warning:", e)


# ---------------- Демонстрационный вход по ролям ----------------
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        role = request.form.get('role', '')
        password = request.form.get('password', '')
        doctor_id = request.form.get('doctor_id', type=int)
        if role not in DEMO_ROLES:
            flash('❌ Выберите корректную демонстрационную роль.')
            return redirect(url_for('login'))
        # Пациент входит без пароля: это учебный демонстрационный режим.
        if role != 'patient' and password != DEMO_PASSWORDS[role]:
            flash('❌ Неверный демонстрационный пароль.')
            return redirect(url_for('login'))
        if role == 'doctor':
            conn = get_db()
            cur = conn.cursor()
            try:
                cur.execute('SELECT id_doctor FROM doctor WHERE id_doctor = %s', (doctor_id,))
                if not cur.fetchone():
                    flash('❌ Выберите существующего врача.')
                    return redirect(url_for('login'))
            finally:
                cur.close()
                conn.close()
        session.clear()
        session['role'] = role
        if role == 'doctor':
            session['doctor_id'] = doctor_id
        return redirect(url_for('home_for_role'))

    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute('SELECT id_doctor, full_name, specialty FROM doctor ORDER BY full_name')
        doctors = cur.fetchall()
    finally:
        cur.close()
        conn.close()
    return render_template('login.html', doctors=doctors)

@app.route('/logout', methods=['POST', 'GET'])
def logout():
    session.clear()
    flash('Вы вышли из демонстрационного аккаунта.')
    return redirect(url_for('login'))

@app.route('/home')
def home_for_role():
    role = session.get('role')
    if role == 'admin':
        return redirect(url_for('admin'))
    if role == 'doctor':
        return redirect(url_for('doctor'))
    if role == 'patient':
        return redirect(url_for('index'))
    return redirect(url_for('login'))

# ============================================================
#  ЗАДАЧА 1: Свободные слоты врача на день
# ============================================================
@app.route('/api/slots/<int:doctor_id>')
def api_free_slots(doctor_id):
    date_str = request.args.get('date') or datetime.now().strftime('%Y-%m-%d')
    try:
        datetime.strptime(date_str, '%Y-%m-%d')
    except ValueError:
        return {"error": "date must use YYYY-MM-DD format"}, 400
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT id_slot,
                   TO_CHAR(start_time, 'HH24:MI') AS start_time,
                   TO_CHAR(end_time, 'HH24:MI')   AS end_time,
                   cabinet
            FROM slot
            WHERE id_doctor = %s
              AND slot_date = %s
              AND status = 'Свободен'
              AND (slot_date > CURRENT_DATE
                   OR (slot_date = CURRENT_DATE AND start_time > CURRENT_TIME))
            ORDER BY start_time
        """, (doctor_id, date_str))
        slots = [dict(r) for r in cur.fetchall()]
        return {"doctor_id": doctor_id, "date": date_str, "free_slots": slots}
    finally:
        cur.close()
        conn.close()


# ============================================================
#  ЗАДАЧА 2: Количество записей по специализациям
# ============================================================
@app.route('/api/stats/specialties')
def api_stats_specialties():
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT d.specialty,
                   COUNT(a.id_appointment) AS total,
                   COUNT(*) FILTER (WHERE a.status = 'Запланирован') AS planned,
                   COUNT(a.id_appointment) FILTER (WHERE a.status IN ('Завершён', 'Завершен', 'Завершена')) AS completed,
                   COUNT(a.id_appointment) FILTER (WHERE a.status IN ('Отмена', 'Отменена', 'Отменён', 'Отменен')) AS cancelled,
                   COUNT(a.id_appointment) FILTER (WHERE a.status = 'Не пришел') AS no_show
            FROM doctor d
            LEFT JOIN appointment a ON d.id_doctor = a.id_doctor
            GROUP BY d.specialty
            ORDER BY total DESC
        """)
        return {"stats": [dict(r) for r in cur.fetchall()]}
    finally:
        cur.close()
        conn.close()


# ============================================================
#  ЗАДАЧА 3: История приёмов пациента
# ============================================================
@app.route('/api/patient/history')
@role_required('patient')
def api_patient_history():
    phone = request.args.get('phone', '').strip()
    if not phone:
        return {"error": "phone is required"}, 400
    phone = normalize_phone(phone)
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id_patient, full_name FROM patient WHERE phone = %s", (phone,))
        pat = cur.fetchone()
        if not pat:
            return {"history": [], "message": "Пациент не найден"}
        cur.execute("""
            SELECT a.id_appointment, a.status, a.payment_type,
                   d.full_name AS doctor_name, d.specialty, d.cabinet,
                   s.slot_date, TO_CHAR(s.start_time, 'HH24:MI') AS start_time,
                   srv.name AS service_name,
                   mr.diagnosis AS doctor_diagnosis,
                   mr.recommendations AS doctor_recommendations
            FROM appointment a
            JOIN doctor d  ON a.id_doctor  = d.id_doctor
            LEFT JOIN slot s    ON a.id_slot    = s.id_slot
            LEFT JOIN service srv ON a.id_service = srv.id_service
            LEFT JOIN medical_record mr ON mr.id_appointment = a.id_appointment
            WHERE a.id_patient = %s
            ORDER BY a.id_appointment DESC
        """, (pat['id_patient'],))
        return {"patient": pat['full_name'], "history": [dict(r) for r in cur.fetchall()]}
    finally:
        cur.close()
        conn.close()


# ---------------------------------------------------------------- Главная
@app.route('/')
@role_required('patient')
def index():
    conn = get_db()
    cur = conn.cursor()
    try:
        spec = request.args.get('specialty', '')
        my_phone = request.args.get('my_phone', '').strip()

        cur.execute("SELECT DISTINCT specialty FROM doctor ORDER BY specialty")
        specialties = [r['specialty'] for r in cur.fetchall()]

        sql_doc = """
            SELECT d.id_doctor, d.full_name, d.specialty, d.cabinet, d.rating,
                   COALESCE((SELECT MIN(price) FROM service s
                             WHERE s.specialty = d.specialty), 2500) AS price
            FROM doctor d
        """
        if spec:
            cur.execute(sql_doc + " WHERE d.specialty = %s ORDER BY d.id_doctor", (spec,))
        else:
            cur.execute(sql_doc + " ORDER BY d.id_doctor")
        doctors = cur.fetchall()

        cur.execute("SELECT * FROM service ORDER BY specialty, name")
        services = cur.fetchall()

        for doc in doctors:
            cur.execute("""
                SELECT id_slot, slot_date,
                       TO_CHAR(start_time, 'HH24:MI') AS time_str
                FROM slot
                WHERE id_doctor = %s AND status = 'Свободен'
                  AND (slot_date > CURRENT_DATE
                       OR (slot_date = CURRENT_DATE AND start_time > CURRENT_TIME))
                ORDER BY slot_date, start_time
            """, (doc['id_doctor'],))
            doc['slots'] = cur.fetchall()

        appointments = []
        if my_phone:
            safe_phone = normalize_phone(my_phone)
            cur.execute("""
                SELECT a.id_appointment, a.status, a.payment_type,
                       p.full_name AS patient_name, p.policy_number,
                       d.full_name AS doctor_name, d.specialty, d.cabinet,
                       s.slot_date, TO_CHAR(s.start_time, 'HH24:MI') AS start_time,
                       srv.name AS service_name,
                       COALESCE(srv.duration_min, 30) AS duration_min,
                       mr.diagnosis AS doctor_diagnosis,
                       mr.recommendations AS doctor_recommendations
                FROM appointment a
                JOIN patient p ON a.id_patient = p.id_patient
                JOIN doctor d  ON a.id_doctor  = d.id_doctor
                LEFT JOIN slot s    ON a.id_slot    = s.id_slot
                LEFT JOIN service srv ON a.id_service = srv.id_service
                LEFT JOIN medical_record mr ON mr.id_appointment = a.id_appointment
                WHERE p.phone = %s
                ORDER BY a.id_appointment DESC
            """, (safe_phone,))
            appointments = cur.fetchall()

        return render_template('index.html',
                               doctors=doctors, services=services,
                               appointments=appointments,
                               specialties=specialties,
                               spec_filter=spec,
                               my_phone=my_phone)
    finally:
        cur.close()
        conn.close()


# ---------------------------------------------------------------- Бронирование
@app.route('/book', methods=['POST'])
@role_required('patient')
def book():
    conn = get_db()
    cur = conn.cursor()
    try:
        now = db_now(cur)

        if not request.form.get('consent_agreed'):
            flash('❌ Необходимо дать согласие на обработку персональных данных (152-ФЗ).')
            return redirect(url_for('index'))

        name      = request.form.get('patient_name', '').strip()
        bdate     = request.form.get('birth_date')
        raw_phone = request.form.get('patient_phone', '').strip()
        phone     = normalize_phone(raw_phone)
        email     = (request.form.get('patient_email', '').strip().lower() or None)
        pol_type  = request.form.get('policy_type') or None
        pol_num   = request.form.get('policy_number', '').strip() or None
        pay_type  = request.form.get('payment_type', 'Платно')
        doc_id    = request.form.get('id_doctor')
        srv_id    = request.form.get('id_service') or None
        slot_id   = request.form.get('id_slot') or None
        c_date    = request.form.get('booking_date')
        c_time    = request.form.get('booking_time')

        if not name or not bdate:
            flash('❌ Укажите ФИО и дату рождения пациента.')
            return redirect(url_for('index'))
        if not phone and not email:
            flash('❌ Укажите номер телефона или E-mail для связи.')
            return redirect(url_for('index'))
        if pay_type not in ('Платно', 'ОМС', 'ДМС'):
            flash('❌ Выберите корректный тип оплаты.')
            return redirect(url_for('index'))
        if pay_type in ('ОМС', 'ДМС') and not pol_num:
            flash('❌ Для записи по ОМС или ДМС необходимо указать номер полиса.')
            return redirect(url_for('index'))
        if pay_type in ('ОМС', 'ДМС'):
            pol_type = pay_type
        else:
            pol_type = None
        if pol_num and (len(pol_num) != 16 or not pol_num.isdigit()):
            flash('❌ Номер полиса должен состоять из 16 цифр.')
            return redirect(url_for('index'))

        cur.execute("SELECT full_name, specialty, cabinet FROM doctor WHERE id_doctor = %s", (doc_id,))
        d_info = cur.fetchone()
        if not d_info:
            flash('❌ Выбранный специалист не найден.')
            return redirect(url_for('index'))
        cab = d_info['cabinet'] or '101'

        # Если услуга явно не выбрана, подбираем услугу профиля врача до
        # проверки длительности слота (Б6).
        if not srv_id:
            cur.execute("SELECT id_service FROM service WHERE specialty = %s ORDER BY id_service LIMIT 1",
                        (d_info['specialty'],))
            default_service = cur.fetchone()
            if default_service:
                srv_id = default_service['id_service']

        dur = 30
        if srv_id:
            cur.execute("SELECT duration_min, specialty, name FROM service WHERE id_service = %s", (srv_id,))
            r = cur.fetchone()
            if not r:
                flash('❌ Услуга не найдена.')
                return redirect(url_for('index'))
            if r['specialty'][:5].lower() != d_info['specialty'][:5].lower():
                flash(f"❌ Услуга «{r['name']}» относится к профилю «{r['specialty']}», "
                      f"а врач — «{d_info['specialty']}».")
                return redirect(url_for('index'))
            dur = r['duration_min'] if r['duration_min'] in ALLOWED_DURATIONS else 30

        if not slot_id:
            flash('❌ Запись возможна только на заранее созданный свободный слот из расписания.')
            return redirect(url_for('index'))

        if slot_id:
            cur.execute("""
                SELECT slot_date, start_time, end_time, status, id_doctor
                FROM slot WHERE id_slot = %s FOR UPDATE
            """, (slot_id,))
            sr = cur.fetchone()
            if not sr:
                flash('❌ Слот не найден.')
                return redirect(url_for('index'))
            if sr['status'] != 'Свободен':
                flash('❌ Слот уже занят или заблокирован (Б3).')
                return redirect(url_for('index'))
            if sr['id_doctor'] != int(doc_id):
                flash('❌ Слот принадлежит другому врачу.')
                return redirect(url_for('index'))
            t_date, t_start, t_end = sr['slot_date'], sr['start_time'], sr['end_time']
            slot_duration = int((datetime.combine(t_date, t_end) - datetime.combine(t_date, t_start)).total_seconds() / 60)
            if srv_id and slot_duration != dur:
                flash(f'❌ Длительность выбранной услуги ({dur} мин.) не совпадает с длительностью слота ({slot_duration} мин.).')
                return redirect(url_for('index'))
            dur = slot_duration
        else:
            if not c_date or not c_time:
                flash('❌ Укажите дату и время.')
                return redirect(url_for('index'))
            t_date  = datetime.strptime(c_date, '%Y-%m-%d').date()
            t_start = datetime.strptime(c_time, '%H:%M').time()
            t_end   = (datetime.combine(t_date, t_start) + timedelta(minutes=dur)).time()

            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"slot:{doc_id}:{t_date}",))

            cur.execute("""
                SELECT COUNT(*) AS c FROM slot
                WHERE id_doctor = %s AND slot_date = %s
                  AND (start_time < %s AND end_time > %s)
            """, (doc_id, t_date, t_end, t_start))
            if cur.fetchone()['c'] > 0:
                flash('❌ Выбранное время пересекается с существующим слотом расписания. Выберите свободный слот из списка.')
                return redirect(url_for('index'))

        if datetime.combine(t_date, t_start) <= now:
            flash('❌ Нельзя записаться на прошедшую дату или время (Б1).')
            return redirect(url_for('index'))

        if t_start.hour < WORK_START or t_end.hour > WORK_END \
           or (t_end.hour == WORK_END and t_end.minute > 0):
            flash('❌ Клиника работает с 08:00 до 22:00.')
            return redirect(url_for('index'))

        if t_end <= t_start:
            flash('❌ Время окончания приёма должно быть позже начала (Б2).')
            return redirect(url_for('index'))

        # Ищем одну и ту же карточку пациента по всем переданным идентификаторам.
        # Полис также помогает найти существующую карточку, если телефон не указан.
        phone_digits = re.sub(r'\D', '', phone) if phone else None
        cur.execute("""
            SELECT DISTINCT id_patient
            FROM patient
            WHERE (%s IS NOT NULL AND
                   regexp_replace(COALESCE(phone, ''), '[^0-9]', '', 'g') = %s)
               OR (%s IS NOT NULL AND LOWER(COALESCE(email, '')) = %s)
               OR (%s IS NOT NULL AND policy_number = %s)
            ORDER BY id_patient
        """, (
            phone_digits, phone_digits,
            email, email,
            pol_num, pol_num
        ))
        matched_patients = cur.fetchall()

        if len(matched_patients) > 1:
            flash('❌ Указанные телефон, E-mail или полис относятся к разным карточкам пациентов. Обратитесь к администратору.')
            return redirect(url_for('index'))

        pat = matched_patients[0] if matched_patients else None

        if pat:
            pat_id = pat['id_patient']
            cur.execute("""
                UPDATE patient
                SET full_name = %s,
                    birth_date = %s,
                    phone = COALESCE(%s, phone),
                    email = COALESCE(%s, email),
                    policy_number = COALESCE(%s, policy_number),
                    policy_type = CASE
                        WHEN %s IS NOT NULL THEN %s
                        ELSE policy_type
                    END
                WHERE id_patient = %s
            """, (name, bdate, phone, email, pol_num, pol_num, pol_type, pat_id))
        else:
            cur.execute("""
                INSERT INTO patient (full_name, birth_date, phone, email,
                                     policy_number, policy_type, registration_date)
                VALUES (%s, %s, %s, %s, %s, %s, CURRENT_DATE)
                RETURNING id_patient
            """, (name, bdate, phone, email, pol_num, pol_type))
            pat_id = cur.fetchone()['id_patient']

        cur.execute("""
            SELECT COUNT(*) AS c FROM appointment a
            JOIN slot s ON a.id_slot = s.id_slot
            WHERE a.id_patient = %s AND a.id_doctor = %s
              AND s.slot_date = %s AND a.status NOT IN ('Отмена', 'Отменена', 'Отменён', 'Отменен')
        """, (pat_id, doc_id, t_date))
        if cur.fetchone()['c'] > 0:
            flash('❌ К одному специалисту можно записаться только 1 раз в день.')
            return redirect(url_for('index'))

        cur.execute("""
            SELECT COUNT(*) AS c FROM appointment a
            JOIN slot s ON a.id_slot = s.id_slot
            WHERE a.id_patient = %s AND s.slot_date = %s AND a.status NOT IN ('Отмена', 'Отменена', 'Отменён', 'Отменен')
              AND (s.start_time < %s AND s.end_time > %s)
        """, (pat_id, t_date, t_end, t_start))
        if cur.fetchone()['c'] > 0:
            flash('❌ У вас уже есть другая запись на пересекающееся время.')
            return redirect(url_for('index'))

        cur.execute("""
            INSERT INTO consent (id_patient, consent_type, consent_date, consent_status)
            VALUES (%s, %s, NOW(), 'Действует')
        """, (pat_id, f'Согласие на обработку ПДн (152-ФЗ) {CONSENT_VERSION}'))

        cur.execute("UPDATE slot SET status = 'Занят' WHERE id_slot = %s", (slot_id,))

        if not srv_id:
            cur.execute("SELECT id_service FROM service WHERE specialty = %s LIMIT 1",
                        (d_info['specialty'],))
            s_row = cur.fetchone()
            if not s_row:
                cur.execute("SELECT id_service FROM service LIMIT 1")
                s_row = cur.fetchone()
            srv_id = s_row['id_service'] if s_row else None

        promo_msg = ""
        if d_info['specialty'] == 'Терапевт' and t_date.weekday() == 3:
            promo_msg = " (Акция: −15% на приём терапевта в четверг!)"
        else:
            cur.execute("""
                SELECT COUNT(*) AS c FROM appointment a
                JOIN doctor d ON a.id_doctor = d.id_doctor
                JOIN slot s   ON a.id_slot  = s.id_slot
                WHERE a.id_patient = %s AND d.specialty = %s AND a.status != 'Отмена'
                  AND DATE_TRUNC('month', s.slot_date) = DATE_TRUNC('month', %s::date)
            """, (pat_id, d_info['specialty'], t_date))
            if cur.fetchone()['c'] == 1:
                promo_msg = " (Акция: −20% на повторный приём в этом месяце!)"

        cur.execute("""
            INSERT INTO appointment
                (id_patient, id_doctor, id_slot, id_service,
                 payment_type, status, created_at)
            VALUES (%s, %s, %s, %s, %s, 'Запланирован', NOW())
            RETURNING id_appointment
        """, (pat_id, doc_id, slot_id, srv_id, pay_type))
        app_id = cur.fetchone()['id_appointment']

        log_and_notify(
            cur, 'INSERT', 'appointment', app_id,
            f"Запись №{app_id}: {name} -> {d_info['full_name']}{promo_msg}",
            pat_id, app_id,
            f"Запись к {d_info['full_name']} на {t_date} в {str(t_start)[:5]}, каб. {cab}{promo_msg}"
        )
        conn.commit()
        flash(f'✅ Вы успешно записаны (Заявка №{app_id}) к врачу {d_info["full_name"]}!{promo_msg}')

    except psycopg2.IntegrityError as e:
        conn.rollback()
        app.logger.exception(
            'Booking integrity error: %s; constraint=%s; detail=%s',
            e,
            getattr(getattr(e, 'diag', None), 'constraint_name', None),
            getattr(getattr(e, 'diag', None), 'message_detail', None)
    )
        flash('❌ Не удалось сохранить запись. Подробности ошибки доступны в Terminal.')
    except psycopg2.Error as e:
        conn.rollback()
        app.logger.exception('Database error while booking')
        flash('❌ Ошибка при обращении к базе данных. Проверьте подключение и структуру таблиц.')
    except Exception as e:
        conn.rollback()
        app.logger.exception('Unexpected booking error')
        flash('❌ Не удалось оформить запись. Проверьте введённые данные.')
    finally:
        cur.close()
        conn.close()
    return redirect(url_for('index'))


# ---------------------------------------------------------------- Отмена (с проверкой владельца)
@app.route('/cancel/<int:app_id>', methods=['POST'])
@role_required('patient')
def cancel(app_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        now = db_now(cur)
        phone = normalize_phone(request.form.get('patient_phone', '') or '')

        cur.execute("""
            SELECT a.id_slot, a.id_patient, a.status, p.phone,
                   s.slot_date, s.start_time
            FROM appointment a
            JOIN patient p ON a.id_patient = p.id_patient
            LEFT JOIN slot s ON a.id_slot = s.id_slot
            WHERE a.id_appointment = %s
        """, (app_id,))
        row = cur.fetchone()

        if not row:
            flash('❌ Запись не найдена.')
            return redirect(url_for('index'))

        if not phone or not row['phone'] or phone != normalize_phone(row['phone']):
            flash('❌ Для отмены укажите тот же номер телефона, который использовался при записи.')
            return redirect(url_for('index'))

        if row['status'] in ('Отмена', 'Отменена', 'Отменён', 'Отменен', 'Пришел', 'Завершён', 'Завершен', 'Завершена', 'Не пришел'):
            flash('❌ Эту запись уже нельзя отменить.')
            return redirect(url_for('index'))

        if row['slot_date'] and row['start_time']:
            if datetime.combine(row['slot_date'], row['start_time']) - now < timedelta(hours=CANCEL_HOURS_BEFORE):
                flash(f'❌ Отмена возможна не позднее чем за {CANCEL_HOURS_BEFORE} ч. до приёма. Обратитесь к администратору.')
                return redirect(url_for('index'))

        cur.execute("""
            UPDATE appointment
            SET status = 'Отмена', cancelled_at = NOW()
            WHERE id_appointment = %s
        """, (app_id,))
        if row['id_slot']:
            cur.execute("UPDATE slot SET status = 'Свободен' WHERE id_slot = %s", (row['id_slot'],))

        log_and_notify(
            cur, 'UPDATE', 'appointment', app_id,
            f"Запись №{app_id} отменена",
            row['id_patient'], app_id,
            f"Ваша запись №{app_id} отменена."
        )
        conn.commit()
        flash(f'Запись №{app_id} отменена, слот освобождён.')
    except Exception as e:
        conn.rollback()
        flash(f'❌ Ошибка отмены: {e}')
    finally:
        cur.close()
        conn.close()
    return redirect(url_for('index'))


@app.route('/admin/cancel_force/<int:app_id>', methods=['POST'])
@role_required('admin')
def cancel_force(app_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT a.id_slot, a.id_patient, a.status
            FROM appointment a WHERE a.id_appointment = %s
        """, (app_id,))
        row = cur.fetchone()
        if not row or row['status'] in ('Отмена', 'Завершён', 'Завершен'):
            flash('❌ Отмена невозможна.')
            return redirect(url_for('admin'))

        cur.execute("""
            UPDATE appointment SET status = 'Отмена', cancelled_at = NOW()
            WHERE id_appointment = %s
        """, (app_id,))
        if row['id_slot']:
            cur.execute("UPDATE slot SET status = 'Свободен' WHERE id_slot = %s", (row['id_slot'],))

        log_and_notify(
            cur, 'UPDATE', 'appointment', app_id,
            f"Запись №{app_id} отменена администратором",
            row['id_patient'], app_id,
            f"Ваша запись №{app_id} отменена администратором."
        )
        conn.commit()
        flash(f'Запись №{app_id} отменена администратором.')
    finally:
        cur.close()
        conn.close()
    return redirect(url_for('admin'))


# ---------------------------------------------------------------- Админ
@app.route('/admin')
@role_required('admin')
def admin():
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM doctor ORDER BY id_doctor")
        doctors = cur.fetchall()

        cur.execute("""
            SELECT d.specialty,
                   COUNT(a.id_appointment) AS total_count,
                   COUNT(a.id_appointment) FILTER (WHERE a.status = 'Запланирован') AS planned_count,
                   COUNT(a.id_appointment) FILTER (WHERE a.status IN ('Завершён', 'Завершен', 'Завершена')) AS completed_count,
                   COUNT(a.id_appointment) FILTER (WHERE a.status IN ('Отмена', 'Отменена', 'Отменён', 'Отменен')) AS cancelled_count,
                   COUNT(a.id_appointment) FILTER (WHERE a.status = 'Не пришел') AS no_show_count
            FROM doctor d
            LEFT JOIN appointment a ON d.id_doctor = a.id_doctor
            GROUP BY d.specialty
            ORDER BY total_count DESC
        """)
        stats = cur.fetchall()

        cur.execute("""
            SELECT a.id_appointment, a.status, a.payment_type,
                   p.full_name AS patient_name, p.phone, p.policy_number,
                   d.full_name AS doctor_name, d.specialty,
                   s.slot_date, TO_CHAR(s.start_time, 'HH24:MI') AS start_time
            FROM appointment a
            JOIN patient p ON a.id_patient = p.id_patient
            JOIN doctor d  ON a.id_doctor  = d.id_doctor
            LEFT JOIN slot s ON a.id_slot  = s.id_slot
            ORDER BY a.id_appointment DESC
        """)
        appointments = cur.fetchall()

        cur.execute("""
            SELECT s.id_slot, s.slot_date, s.status, s.cabinet,
                   TO_CHAR(s.start_time, 'HH24:MI') AS start_time,
                   TO_CHAR(s.end_time,   'HH24:MI') AS end_time,
                   d.full_name AS doctor_name, d.id_doctor
            FROM slot s
            JOIN doctor d ON s.id_doctor = d.id_doctor
            WHERE s.slot_date >= CURRENT_DATE
            ORDER BY s.slot_date, s.start_time
            LIMIT 50
        """)
        slots = cur.fetchall()

        cur.execute("SELECT * FROM audit_log ORDER BY action_date DESC LIMIT 15")
        logs = cur.fetchall()

        cur.execute("""
            SELECT n.id_notification, n.notification_type AS type, n.message AS text, n.status,
                   p.full_name AS patient_name
            FROM notification n
            JOIN patient p ON n.id_patient = p.id_patient
            ORDER BY n.sent_at DESC
            LIMIT 15
        """)
        notifications = cur.fetchall()

        return render_template('admin.html',
                               doctors=doctors, appointments=appointments,
                               stats=stats, slots=slots,
                               logs=logs, notifications=notifications)
    finally:
        cur.close()
        conn.close()


@app.route('/admin/add_doctor', methods=['POST'])
@role_required('admin')
def add_doctor():
    conn = get_db()
    cur = conn.cursor()
    try:
        full_name = request.form.get('full_name', '').strip()
        specialty = request.form.get('specialty', '').strip()
        cabinet   = request.form.get('cabinet', '101').strip()
        rating    = float(request.form.get('rating') or 5.0)

        if not full_name or not specialty:
            flash('❌ Укажите ФИО врача и специальность.')
            return redirect(url_for('admin'))

        cur.execute("""
            INSERT INTO doctor (full_name, specialty, cabinet, rating)
            VALUES (%s, %s, %s, %s) RETURNING id_doctor
        """, (full_name, specialty, cabinet, rating))
        doc_id = cur.fetchone()['id_doctor']

        tomorrow = (db_now(cur) + timedelta(days=1)).date()
        for hour, minute in [(9, 0), (9, 30), (10, 0)]:
            s_time = datetime.strptime(f"{hour}:{minute:02d}", "%H:%M").time()
            e_time = (datetime.combine(tomorrow, s_time) + timedelta(minutes=30)).time()
            cur.execute("""
                INSERT INTO slot (id_doctor, slot_date, start_time, end_time, status, cabinet)
                VALUES (%s, %s, %s, %s, 'Свободен', %s)
            """, (doc_id, tomorrow, s_time, e_time, cabinet))

        log_and_notify(cur, 'INSERT', 'doctor', doc_id,
                       f"Добавлен врач {full_name} ({specialty}, каб. {cabinet}) + слоты на {tomorrow}")
        conn.commit()
        flash(f'✅ Врач {full_name} добавлен, слоты на {tomorrow} созданы.')
    except Exception as e:
        conn.rollback()
        flash(f'❌ Ошибка: {e}')
    finally:
        cur.close()
        conn.close()
    return redirect(url_for('admin'))


@app.route('/admin/noshow/<int:app_id>', methods=['POST'])
@role_required('admin')
def noshow(app_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        now = db_now(cur)
        cur.execute("""
            SELECT a.status, s.slot_date, s.start_time
            FROM appointment a JOIN slot s ON a.id_slot = s.id_slot
            WHERE a.id_appointment = %s
        """, (app_id,))
        r = cur.fetchone()
        if not r:
            flash('❌ Запись не найдена.')
        elif datetime.combine(r['slot_date'], r['start_time']) > now:
            flash('❌ Неявку можно отметить только после начала времени приёма.')
        elif r['status'] in ('Отмена', 'Отменена', 'Отменён', 'Отменен', 'Завершён', 'Завершен', 'Завершена', 'Не пришел'):
            flash('❌ Нельзя изменить статус этой записи.')
        else:
            cur.execute("UPDATE appointment SET status = 'Не пришел' WHERE id_appointment = %s", (app_id,))
            if cur.rowcount == 0:
                flash('❌ Запись не найдена.')
            else:
                log_and_notify(cur, 'UPDATE', 'appointment', app_id,
                               f"Отмечена неявка по записи №{app_id}")
                conn.commit()
                flash(f'Запись №{app_id}: неявка отмечена.')
    finally:
        cur.close()
        conn.close()
    return redirect(url_for('admin'))


@app.route('/admin/add_slot', methods=['POST'])
@role_required('admin')
def add_slot():
    conn = get_db()
    cur = conn.cursor()
    try:
        now = db_now(cur)
        doc_id  = request.form.get('id_doctor')
        s_date  = datetime.strptime(request.form.get('slot_date'), '%Y-%m-%d').date()
        s_time  = datetime.strptime(request.form.get('start_time'), '%H:%M').time()
        dur     = int(request.form.get('duration', 30))
        e_time  = (datetime.combine(s_date, s_time) + timedelta(minutes=dur)).time()

        if datetime.combine(s_date, s_time) <= now:
            flash('❌ Нельзя добавить слот на прошедшее время (Б1).')
            return redirect(url_for('admin'))
        if s_time.hour < WORK_START or e_time.hour > WORK_END \
           or (e_time.hour == WORK_END and e_time.minute > 0):
            flash(f'❌ График клиники: 0{WORK_START}:00 – {WORK_END}:00.')
            return redirect(url_for('admin'))
        if dur not in ALLOWED_DURATIONS:
            flash('❌ Длительность слота должна быть 30, 45 или 60 минут (Б6).')
            return redirect(url_for('admin'))

        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"slot:{doc_id}:{s_date}",))

        cur.execute("""
            SELECT COUNT(*) AS c FROM slot
            WHERE id_doctor = %s AND slot_date = %s
              AND (start_time < %s AND end_time > %s)
        """, (doc_id, s_date, e_time, s_time))
        if cur.fetchone()['c'] > 0:
            flash('❌ У врача уже есть слот, пересекающийся с этим временем.')
            return redirect(url_for('admin'))

        cur.execute("SELECT cabinet FROM doctor WHERE id_doctor = %s", (doc_id,))
        cab = cur.fetchone()['cabinet'] or '101'
        cur.execute("""
            INSERT INTO slot (id_doctor, slot_date, start_time, end_time, status, cabinet)
            VALUES (%s, %s, %s, %s, 'Свободен', %s) RETURNING id_slot
        """, (doc_id, s_date, s_time, e_time, cab))
        new_slot_id = cur.fetchone()['id_slot']

        log_and_notify(cur, 'INSERT', 'slot', new_slot_id,
                       f"Добавлен слот {s_date} {s_time} ({dur} мин, каб. {cab})")
        conn.commit()
        flash('Слот добавлен.')
    except Exception as e:
        conn.rollback()
        flash(f'❌ Ошибка: {e}')
    finally:
        cur.close()
        conn.close()
    return redirect(url_for('admin'))


@app.route('/admin/block_slot/<int:slot_id>', methods=['POST'])
@role_required('admin')
def block_slot(slot_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        reason = request.form.get('reason', 'Внутреннее мероприятие')
        cur.execute("SELECT status FROM slot WHERE id_slot = %s FOR UPDATE", (slot_id,))
        s = cur.fetchone()
        if not s or s['status'] != 'Свободен':
            flash('❌ Нельзя заблокировать слот, на котором есть запись пациента!')
        else:
            cur.execute("UPDATE slot SET status = 'Заблокирован' WHERE id_slot = %s", (slot_id,))
            log_and_notify(cur, 'UPDATE', 'slot', slot_id,
                           f"Слот №{slot_id} заблокирован. Причина: {reason}")
            conn.commit()
            flash('Слот заблокирован и скрыт от онлайн-записи.')
    finally:
        cur.close()
        conn.close()
    return redirect(url_for('admin'))


@app.route('/admin/delete_slot/<int:slot_id>', methods=['POST'])
@role_required('admin')
def delete_slot(slot_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT status FROM slot WHERE id_slot = %s FOR UPDATE", (slot_id,))
        s = cur.fetchone()
        if not s:
            flash('❌ Слот не найден.')
        elif s['status'] != 'Свободен':
            flash('❌ Нельзя удалить занятый или заблокированный слот!')
        else:
            cur.execute("DELETE FROM slot WHERE id_slot = %s", (slot_id,))
            log_and_notify(cur, 'DELETE', 'slot', slot_id, f"Удалён слот №{slot_id}")
            conn.commit()
            flash('Слот удалён.')
    finally:
        cur.close()
        conn.close()
    return redirect(url_for('admin'))


# ---------------------------------------------------------------- Перенос
@app.route('/reschedule/<int:app_id>', methods=['POST'])
@role_required('admin', 'doctor')
def reschedule(app_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        now = db_now(cur)
        new_slot_id = request.form.get('new_slot_id')
        # No client-submitted form field is accepted as proof of administrator rights.

        cur.execute("""
            SELECT a.id_slot AS old_slot_id, a.id_patient, a.id_doctor, a.status,
                   s.slot_date, s.start_time
            FROM appointment a
            JOIN slot s ON a.id_slot = s.id_slot
            WHERE a.id_appointment = %s
            FOR UPDATE
        """, (app_id,))
        app_row = cur.fetchone()
        if not app_row:
            flash('❌ Запись не найдена.')
            return redirect(url_for('doctor') if session.get('role') == 'doctor' else url_for('admin'))
        if session.get('role') == 'doctor' and app_row['id_doctor'] != session.get('doctor_id'):
            flash('⛔ Нельзя переносить запись другого врача.')
            return redirect(url_for('doctor'))
        if app_row['status'] in ('Отмена', 'Завершён', 'Завершен', 'Не пришел'):
            flash('❌ Эту запись нельзя перенести.')
            return redirect(url_for('doctor') if session.get('role') == 'doctor' else url_for('admin'))

        cur.execute("""
            SELECT id_doctor, slot_date, start_time, status
            FROM slot WHERE id_slot = %s FOR UPDATE
        """, (new_slot_id,))
        new_slot = cur.fetchone()

        if (not new_slot or new_slot['status'] != 'Свободен'
                or new_slot['id_doctor'] != app_row['id_doctor']):
            flash('❌ Перенос возможен только в открытый слот этого же врача.')
            return redirect(url_for('doctor') if session.get('role') == 'doctor' else url_for('admin'))

        if datetime.combine(app_row['slot_date'], app_row['start_time']) - now \
           < timedelta(hours=DOCTOR_RESCHEDULE_HOURS):
            flash(f'❌ Перенос менее чем за {DOCTOR_RESCHEDULE_HOURS} ч. недоступен в учебной версии.')
            return redirect(url_for('doctor') if session.get('role') == 'doctor' else url_for('admin'))

        cur.execute("UPDATE slot SET status = 'Свободен' WHERE id_slot = %s", (app_row['old_slot_id'],))
        cur.execute("UPDATE slot SET status = 'Занят'    WHERE id_slot = %s", (new_slot_id,))
        cur.execute("UPDATE appointment SET id_slot = %s WHERE id_appointment = %s", (new_slot_id, app_id))

        log_and_notify(
            cur, 'UPDATE', 'appointment', app_id,
            f"Запись №{app_id} перенесена на слот №{new_slot_id}",
            app_row['id_patient'], app_id,
            f"Ваш приём перенесён на {new_slot['slot_date']} в {str(new_slot['start_time'])[:5]}"
        )
        conn.commit()
        flash(f'Запись №{app_id} успешно перенесена.')
    except Exception as e:
        conn.rollback()
        flash(f'❌ Ошибка переноса: {e}')
    finally:
        cur.close()
        conn.close()
    if session.get('role') == 'doctor':
        return redirect(url_for('doctor', date=request.form.get('date') or None))
    return redirect(url_for('admin'))


# ---------------------------------------------------------------- Уведомления
@app.route('/admin/send_notif/<int:notif_id>', methods=['POST'])
@role_required('admin')
def send_notif(notif_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            UPDATE notification
            SET status = 'Отправлено', sent_at = NOW()
            WHERE id_notification = %s
        """, (notif_id,))
        if cur.rowcount == 0:
            flash('❌ Уведомление не найдено.')
        else:
            conn.commit()
            flash('Уведомление отправлено.')
    finally:
        cur.close()
        conn.close()
    return redirect(url_for('admin'))


# ---------------------------------------------------------------- Врач
@app.route('/doctor')
@role_required('doctor')
def doctor():
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM doctor ORDER BY id_doctor")
        doctors = cur.fetchall()
        sel_id = session.get('doctor_id')
        if not sel_id:
            flash('❌ Для демонстрационного аккаунта врача не выбран профиль.')
            return redirect(url_for('logout'))
        selected_date = request.args.get('date') or db_now(cur).date().isoformat()
        try:
            datetime.strptime(selected_date, '%Y-%m-%d')
        except ValueError:
            selected_date = db_now(cur).date().isoformat()

        cur.execute("""
            SELECT a.id_appointment, a.status, a.id_patient,
                   p.full_name AS patient_name, p.birth_date, p.phone, p.policy_number,
                   s.slot_date, TO_CHAR(s.start_time, 'HH24:MI') AS start_time,
                   srv.name AS service_name,
                   (SELECT COUNT(*) FROM appointment a2
                     WHERE a2.id_patient = a.id_patient AND a2.status = 'Завершён') AS past_visits,
                   mr.diagnosis AS doctor_diagnosis,
                   mr.recommendations AS doctor_recommendations
            FROM appointment a
            JOIN patient p ON a.id_patient = p.id_patient
            LEFT JOIN slot s ON a.id_slot = s.id_slot
            LEFT JOIN service srv ON a.id_service = srv.id_service
            LEFT JOIN medical_record mr ON mr.id_appointment = a.id_appointment
            WHERE a.id_doctor = %s AND s.slot_date = %s
            ORDER BY s.start_time
        """, (sel_id, selected_date))
        appointments = cur.fetchall()

        cur.execute("""
            SELECT id_slot, slot_date, TO_CHAR(start_time, 'HH24:MI') AS start_time,
                   TO_CHAR(end_time, 'HH24:MI') AS end_time, status
            FROM slot
            WHERE id_doctor = %s AND slot_date = %s
            ORDER BY start_time
        """, (sel_id, selected_date))
        doctor_slots = cur.fetchall()

        return render_template('doctor.html',
                               doctors=doctors, selected_id=sel_id,
                               appointments=appointments,
                               doctor_slots=doctor_slots, selected_date=selected_date)
    finally:
        cur.close()
        conn.close()


@app.route('/doctor/complete/<int:app_id>', methods=['POST'])
@role_required('doctor')
def complete(app_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        now = db_now(cur)
        diagnosis = request.form.get('diagnosis', '').strip()
        recommendations = request.form.get('recommendations', '').strip()
        if not diagnosis:
            flash('❌ Укажите диагноз или статус «Здоров» перед завершением приёма.')
            return redirect(url_for('doctor', date=request.form.get('date') or None))

        cur.execute("""
            SELECT a.status, a.id_doctor, s.slot_date, s.start_time, s.end_time
            FROM appointment a JOIN slot s ON a.id_slot = s.id_slot
            WHERE a.id_appointment = %s
        """, (app_id,))
        r = cur.fetchone()
        if not r:
            flash('❌ Запись не найдена.')
        elif r['id_doctor'] != session.get('doctor_id'):
            flash('⛔ Эта запись не относится к вашему профилю врача.')
        elif datetime.combine(r['slot_date'], r['start_time']) > now:
            flash('❌ Нельзя завершить приём до его начала.')
        elif r['status'] in ('Отмена', 'Отменена', 'Отменён', 'Отменен', 'Завершён', 'Завершен', 'Завершена', 'Не пришел'):
            flash('❌ Приём уже закрыт.')
        else:
            cur.execute("UPDATE appointment SET status = 'Завершён' WHERE id_appointment = %s", (app_id,))
            cur.execute("""
                INSERT INTO medical_record (id_appointment, diagnosis, recommendations)
                VALUES (%s, %s, %s)
                ON CONFLICT (id_appointment) DO UPDATE SET
                    diagnosis = EXCLUDED.diagnosis,
                    recommendations = EXCLUDED.recommendations,
                    created_at = NOW()
            """, (app_id, diagnosis, recommendations or None))
            log_and_notify(cur, 'UPDATE', 'appointment', app_id,
                           f"Приём завершён. Диагноз: {diagnosis}. Рекомендации: {recommendations}")
            conn.commit()
            flash(f'Приём №{app_id} завершён.')
    finally:
        cur.close()
        conn.close()
    return redirect(url_for('doctor', date=request.form.get('date') or None))


# ---------------------------------------------------------------- Врач: блокировка слота
@app.route('/doctor/block_slot/<int:slot_id>', methods=['POST'])
@role_required('doctor')
def doctor_block_slot(slot_id):
    conn = get_db()
    cur = conn.cursor()
    try:
        doc_id = session.get('doctor_id')
        selected_date = request.form.get('date')
        reason = request.form.get('reason', 'Личное время')
        cur.execute("SELECT status, id_doctor FROM slot WHERE id_slot = %s FOR UPDATE", (slot_id,))
        s = cur.fetchone()
        if not s or s['id_doctor'] != doc_id:
            flash('❌ Этот слот не относится к выбранному врачу.')
        elif s['status'] != 'Свободен':
            flash('❌ Нельзя заблокировать слот, на котором есть запись пациента!')
        else:
            cur.execute("UPDATE slot SET status = 'Заблокирован' WHERE id_slot = %s", (slot_id,))
            log_and_notify(cur, 'UPDATE', 'slot', slot_id,
                           f"Врач заблокировал слот №{slot_id}. Причина: {reason}")
            conn.commit()
            flash('Слот заблокирован.')
    finally:
        cur.close()
        conn.close()
        selected_date = request.form.get('date')
    return redirect(url_for('doctor', doc_id=doc_id, date=selected_date))

@app.route('/health')
def health():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute('SELECT 1')
        cur.fetchone()
        cur.close()
        conn.close()
        return {'status': 'ok', 'database': 'connected'}
    except Exception:
        app.logger.exception('Health check failed')
        return {'status': 'error', 'database': 'unavailable'}, 503


if __name__ == '__main__':
    ensure_schema()
    ensure_indexes()
    debug = os.getenv('FLASK_DEBUG', '0') == '1'
    app.run(debug=debug, use_reloader=False, port=5002, host='127.0.0.1')