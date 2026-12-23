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
