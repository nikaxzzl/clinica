// ---------- Запись по готовому слоту врача ----------
function openSlotBooking(btn) {
    const modal = document.getElementById('bookingModal');
    const docSelect = document.getElementById('selectDoctor');
    const slotInput = document.getElementById('inputSlotId');
    const customBlock = document.getElementById('customDateTimeBlock');
    const dateInput = document.getElementById('inputDate');
    const timeInput = document.getElementById('inputTime');

    const doctorId = btn.getAttribute('data-doctor-id');
    const doctorName = btn.getAttribute('data-doctor-name');
    const spec = btn.getAttribute('data-specialty');
    const slotId = btn.getAttribute('data-slot-id');
    const slotInfo = btn.getAttribute('data-slot-info');

    document.getElementById('modal-doc-info').innerText = `${doctorName} (${spec}) · ${slotInfo}`;
    if (docSelect) docSelect.value = String(doctorId);
    if (slotInput) slotInput.value = slotId;

    if (customBlock) customBlock.style.display = 'none';
    if (dateInput) { dateInput.required = false; dateInput.value = ''; }
    if (timeInput) { timeInput.required = false; timeInput.value = ''; }

    if (modal) { modal.style.display = 'flex'; document.body.style.overflow = 'hidden'; }
}

// ---------- Свободная запись ----------
function openCustomBooking(doctorId = null) {
    const modal = document.getElementById('bookingModal');
    const docSelect = document.getElementById('selectDoctor');
    const slotInput = document.getElementById('inputSlotId');
    const customBlock = document.getElementById('customDateTimeBlock');
    const dateInput = document.getElementById('inputDate');
    const timeInput = document.getElementById('inputTime');

    document.getElementById('modal-doc-info').innerText = 'Выберите специалиста, удобную дату и время';
    if (slotInput) slotInput.value = '';
    if (doctorId !== null && docSelect) {
        docSelect.value = String(doctorId);
    }

    if (customBlock) customBlock.style.display = 'flex';
    if (dateInput) {
        dateInput.required = true;
        dateInput.value = '';
        dateInput.min = (() => { const d = new Date(); const y = d.getFullYear(); const m = String(d.getMonth()+1).padStart(2,'0'); const day = String(d.getDate()).padStart(2,'0'); return `${y}-${m}-${day}`; })();
    }
    if (timeInput) { timeInput.required = true; timeInput.value = ''; }

    updateTimeMax();
    if (modal) { modal.style.display = 'flex'; document.body.style.overflow = 'hidden'; }
}

function closeBooking() {
    const modal = document.getElementById('bookingModal');
    if (modal) modal.style.display = 'none';
    document.body.style.overflow = '';
}

// ---------- Тип оплаты ↔ полис ----------
function togglePolicyField() {
    const pay = document.getElementById('selectPayment').value;
    const polType = document.getElementById('selectPolicyType');
    const polInput = document.getElementById('inputPolicyNumber');
    if (!polType || !polInput) return;
    if (pay === 'По полису ОМС') {
        polType.value = 'ОМС';
        polInput.required = true;
    } else if (pay === 'По полису ДМС') {
        polType.value = 'ДМС';
        polInput.required = true;
    } else {
        polType.value = '';
        polInput.required = false;
    }
}

// ---------- max для времени с учётом длительности услуги ----------
function updateTimeMax() {
    const srvSel = document.getElementById('selectService');
    const timeInp = document.getElementById('inputTime');
    if (!srvSel || !timeInp) return;

    const opt = srvSel.options[srvSel.selectedIndex];
    const m = opt && opt.text.match(/(\d+)\s*мин/);
    const dur = m ? parseInt(m[1], 10) : 30;

    const end = new Date(2000, 0, 1, 22, 0, 0);
    end.setMinutes(end.getMinutes() - dur);
    const hh = String(end.getHours()).padStart(2, '0');
    const mm = String(end.getMinutes()).padStart(2, '0');
    timeInp.max = `${hh}:${mm}`;
}

document.addEventListener('DOMContentLoaded', function () {
    const today = (() => { const d = new Date(); const y = d.getFullYear(); const m = String(d.getMonth()+1).padStart(2,'0'); const day = String(d.getDate()).padStart(2,'0'); return `${y}-${m}-${day}`; })();
    const dateInput = document.getElementById('inputDate');
    if (dateInput) dateInput.min = today;

    const srvSel = document.getElementById('selectService');
    if (srvSel) srvSel.addEventListener('change', updateTimeMax);
});

// ---------- Закрытие модалки ----------
window.addEventListener('click', function (event) {
    const modal = document.getElementById('bookingModal');
    if (event.target === modal) closeBooking();
});

document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') closeBooking();
});

// Связанные поля формы: контакт обязателен хотя бы один, полис зависит от оплаты.
document.addEventListener('DOMContentLoaded', function () {
    const form = document.getElementById('bookingForm');
    if (!form) return;
    const phone = form.querySelector('[name="patient_phone"]');
    const email = form.querySelector('[name="patient_email"]');
    const payment = document.getElementById('selectPayment');
    const policyType = document.getElementById('selectPolicyType');
    const policyNumber = document.getElementById('inputPolicyNumber');
    function syncContacts() {
        const hasPhone = phone && phone.value.trim();
        const hasEmail = email && email.value.trim();
        if (phone) phone.setCustomValidity(!hasPhone && !hasEmail ? 'Укажите телефон или E-mail.' : '');
        if (email) email.setCustomValidity(!hasPhone && !hasEmail ? 'Укажите телефон или E-mail.' : '');
    }
    [phone, email].filter(Boolean).forEach(el => el.addEventListener('input', syncContacts));
    if (payment) payment.addEventListener('change', togglePolicyField);
    if (policyType && policyNumber) policyType.addEventListener('change', () => {
        policyNumber.required = Boolean(policyType.value);
        if (!policyType.value && payment && payment.value === 'Платно') policyNumber.value = '';
    });
    syncContacts();
    togglePolicyField();
});
