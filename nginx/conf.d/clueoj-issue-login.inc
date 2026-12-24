# Old crawled login -> ticket -> login -> ticket links can exceed uWSGI's
# request block before Django runs. Match only a second local ticket layer.
location = /accounts/login/ {
    absolute_redirect off;
    set $issue_login_next "$request_method:$arg_next";
    # Some clients re-encoded the colon and inner ?issue_url= one fewer time.
    if ($issue_login_next ~* "(?x)
        ^(?:GET|HEAD):(?:/|%2F)tickets(?:/|%2F)new%3Fissue_url%3D
        https?%(?:25)?3A(?:/|%252F){2}(?:oj\.clue\.edu\.vn|oj\.clue\.id\.vn|clue\.id\.vn)
        (?:/|%252F)accounts(?:/|%252F)login(?:/|%252F)%253Fnext%253D
        (?:/|%252F|%25252F)tickets(?:/|%252F|%25252F)new%25(?:25)?3Fissue_url%25(?:25)?3D
    ") {
        add_header Cache-Control "private, no-store" always;
        add_header Referrer-Policy no-referrer always;
        return 302 /accounts/login/?next=/tickets/new;
    }
    try_files "" @uwsgi;
}

# Old ticket -> login -> ticket links can also reach the form directly.
# Match the raw URI so extra or duplicate outer arguments stay with Django.
location = /tickets/new {
    absolute_redirect off;
    set $issue_ticket_request "$request_method:$request_uri";
    if ($issue_ticket_request ~ "(?x)
        ^(?:GET|HEAD):/tickets/new[?]issue_url=
        (?i:https?%3a(?:/|%2f){2}(?:oj\.clue\.edu\.vn|oj\.clue\.id\.vn|clue\.id\.vn))
        (?:/|%2[Ff])accounts(?:/|%2[Ff])login(?:/|%2[Ff])%3[Ff]next%3[Dd]
        (?:/|%(?:25)?2[Ff])tickets(?:/|%(?:25)?2[Ff])new%253[Ff]issue_url%253[Dd][^&;]+$
    ") {
        add_header Cache-Control "private, no-store" always;
        add_header Referrer-Policy no-referrer always;
        return 302 /tickets/new;
    }
    try_files "" @uwsgi;
}
