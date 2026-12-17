(function ($) {
    $(function () {
        const group = $('#problem_pins-group');
        if (!group.length) return;

        const limit = Number(group.find('[name="problem_pins-MAX_NUM_FORMS"]').val());
        const counter = $('<output>', {id: 'pinned-problem-count'});
        group.find('h2').first().append(' ', counter);

        function activeRows() {
            return group.find('tr.form-row').not('.empty-form').filter(function () {
                return !$(this).find('input[name$="-DELETE"]').prop('checked');
            });
        }

        function updateCount() {
            const count = activeRows().find('select[name$="-problem"]').filter(function () {
                return Boolean(this.value);
            }).length;
            counter.text(count + '/' + limit);
        }

        group.on('change', 'select[name$="-problem"], input[name$="-DELETE"]', updateCount);
        $(document).on('formset:added', function (event, row, prefix) {
            if (prefix !== 'problem_pins') return;
            const taken = new Set(activeRows().find('input[name$="-position"]').map(function () {
                return Number(this.value);
            }).get());
            const positions = Array.from({length: limit}, (_, index) => index + 1);
            const firstAvailable = positions.find(number => !taken.has(number));
            if (firstAvailable !== undefined) row.find('input[name$="-position"]').val(firstAvailable);
            updateCount();
        });
        $(document).on('formset:removed', function (event, row, prefix) {
            if (prefix === 'problem_pins') updateCount();
        });
        updateCount();
    });
}(jQuery));
