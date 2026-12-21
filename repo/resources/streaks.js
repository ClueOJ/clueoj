/* Progressive enhancement: the annual calendar remains usable without JS. */
(() => {
    const page = document.querySelector('.streak-page');
    if (!page) return;
    const switcher = page.querySelector('.streak-view-switch');
    const picker = page.querySelector('.streak-month-picker');
    const select = page.querySelector('#streak-month-select');
    const grid = page.querySelector('.streak-month-grid');
    const heading = page.querySelector('.streak-month h3');
    const cells = [...page.querySelector('.streak-heat-grid').children];
    // The server already laid out Monday-first weeks in Vietnam time.
    const starts = [];
    cells.forEach((cell, index) => {
        if (cell.hasAttribute('data-month-start')) starts.push(index);
    });
    if (starts.length !== 12) return;
    const buttons = [...page.querySelectorAll('[data-streak-view]')];
    const params = new URLSearchParams(window.location.search);
    const requested = params.get('view');
    const month = Number(params.get('month'));
    const selectedDay = page.querySelector('#streak-day');
    if (selectedDay) {
        page.querySelectorAll('[data-streak-day]').forEach(cell => {
            if (cell.dataset.streakDay === selectedDay.dataset.day) cell.classList.add('selected');
        });
    }
    if (month >= 1 && month <= 12 && Number.isInteger(month)) select.value = String(month);
    function updateMonth() {
        const index = select.selectedIndex;
        if (page.dataset.view !== 'month' || grid.dataset.month === select.value) return;
        const first = starts[index];
        const end = starts[index + 1] || cells.length;
        const monday = first - first % 7;
        const days = document.createDocumentFragment();
        for (let i = monday; i < monday + 42; i++) {
            if (i < first || i >= end || cells[i].classList.contains('blank')) {
                const blank = document.createElement('span');
                blank.className = 'streak-day blank';
                blank.setAttribute('aria-hidden', 'true');
                days.append(blank);
            } else {
                const day = cells[i].cloneNode(false);
                day.classList.replace('streak-heat-cell', 'streak-day');
                day.removeAttribute('data-month-start');
                day.textContent = String(i - first + 1);
                days.append(day);
            }
        }
        heading.textContent = select.options[index].textContent;
        grid.replaceChildren(days);
        grid.dataset.month = select.value;
    }
    function setView(view) {
        page.dataset.view = view;
        buttons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.streakView === view)));
        picker.hidden = view !== 'month';
        updateMonth();
    }
    buttons.forEach(button => button.addEventListener('click', () => setView(button.dataset.streakView)));
    select.addEventListener('change', updateMonth);
    // Keep the chosen presentation through day, year, and history navigation.
    page.addEventListener('click', event => {
        const link = event.target.closest('a[href^="?year="]');
        if (!link) return;
        const url = new URL(link.href);
        url.searchParams.set('view', page.dataset.view);
        url.searchParams.set('month', url.searchParams.has('day') ? String(Number(url.searchParams.get('day').slice(5, 7))) : select.value);
        link.setAttribute('href', url.search + url.hash);
    });
    setView(['month', 'year'].includes(requested) ? requested : (window.matchMedia('(max-width: 600px)').matches ? 'month' : 'year'));
    switcher.hidden = false;
})();
