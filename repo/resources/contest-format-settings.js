document.addEventListener('DOMContentLoaded', function () {
    const reference = document.querySelector('.contest-format-reference');
    if (reference) {
        const summary = reference.querySelector('summary');
        reference.querySelector('[data-close-legacy-formats]').addEventListener('click', function () {
            reference.open = false;
            summary.focus();
        });
    }

    const format = document.getElementById('id_format_name');
    const scoreOnly = document.querySelector('[data-vnoj-setting="score-only"]');
    if (!format || !scoreOnly) {
        return;
    }

    const controls = format.form.querySelectorAll('[data-vnoj-setting]');

    function updateVnojSettings() {
        for (const control of controls) {
            const show = format.value === 'vnoj' && (control === scoreOnly || !scoreOnly.checked);
            control.disabled = !show;
            control.closest('.form-row, tr').style.display = show ? '' : 'none';
        }
    }

    format.addEventListener('change', updateVnojSettings);
    scoreOnly.addEventListener('change', updateVnojSettings);
    updateVnojSettings();
});
