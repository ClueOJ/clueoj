$(function () {
    var $menu = $('#notification-menu');
    if (!$menu.length) return;

    var menu = $menu[0];
    var summary = $menu.children('summary')[0];
    var $panel = $menu.children('.notification-panel');
    var $count = $(summary).find('.notification-count');
    var $items = $panel.find('.notification-items');
    var $markAll = $panel.find('.notification-mark-all');
    var $status = $panel.find('.notification-status');
    var dropdownRequest;

    function showStatus(message) {
        $status.text(message).prop('hidden', !message);
    }

    function refresh() {
        if (dropdownRequest) dropdownRequest.abort();
        if (menu.open && !$items.children().length) showStatus(menu.dataset.loading);

        dropdownRequest = $.getJSON(menu.dataset.dropdownUrl)
            .done(function (data) {
                $count.text(data.unread_count).prop('hidden', data.unread_count === 0);
                $markAll.prop('hidden', data.unread_count === 0);
                $items.html(data.items_html);
                showStatus('');
            })
            .fail(function (xhr, status) {
                if (status !== 'abort') showStatus(menu.dataset.loadError);
            })
            .always(function () { dropdownRequest = null; });
    }

    $menu.on('toggle', function () {
        if (menu.open) refresh();
    });

    $(document).on('click', function (event) {
        if (menu.open && !menu.contains(event.target)) menu.open = false;
    });
    $menu.on('keydown', function (event) {
        if (event.key === 'Escape' && menu.open) {
            menu.open = false;
            summary.focus();
        }
    });

    $panel[0].addEventListener('submit', function (event) {
        event.preventDefault();
        // Handle these forms before the site's submit handler disables every submit button.
        event.stopPropagation();
        var form = event.target;
        var $form = $(form);
        var $button = $form.find('button');
        var restoreFocus = $button[0] === document.activeElement;

        $button.prop('disabled', true);
        $.post(form.action, $form.serialize())
            .done(function () {
                if (restoreFocus && menu.open) summary.focus();
                refresh();
            })
            .fail(function () { showStatus(menu.dataset.updateError); })
            .always(function () { $button.prop('disabled', false); });
    }, true);

    $(window).on('focus', refresh);
    if (window.event_dispatcher && menu.dataset.channel) {
        var onNotification = function (message) {
            if (message.type === 'notification') refresh();
        };
        window.event_dispatcher.on(menu.dataset.channel, onNotification);
        if (menu.dataset.broadcastChannel) {
            window.event_dispatcher.on(menu.dataset.broadcastChannel, onNotification);
        }
    }
});
