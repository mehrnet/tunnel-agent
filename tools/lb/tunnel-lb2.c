#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define MAX_GROUPS 64
#define MAX_BACKENDS 32
#define BUF_SZ 16384
#define MAX_EVENTS 2048
#define RECENT_MAX 2048
#define HALF_CLOSE_TIMEOUT_MS 60000ULL
#define BACKEND_CONNECT_TIMEOUT_MS 50
#define STATS_PATH_DEFAULT "/run/tunnel-lb-stats.json"
#define HEALTH_PATH_DEFAULT "/run/tunnel-lb-health"

enum CloseReason {
    CR_NONE = 0,
    CR_FIN,
    CR_CLIENT_EOF,
    CR_BACKEND_EOF,
    CR_CLIENT_RESET,
    CR_BACKEND_RESET,
    CR_HALF_CLOSE_TIMEOUT,
    CR_ERROR,
    CR_COUNT
};

static const char *close_reason_names[CR_COUNT] = {
    "none", "fin", "client_eof", "backend_eof", "client_reset", "backend_reset",
    "half_close_timeout", "error"
};

static volatile sig_atomic_t running = 1;
static time_t stats_started_epoch = 0;
static unsigned long long stat_total_sessions = 0;
static unsigned long long stat_active_sessions = 0;
static unsigned long long stat_closed_sessions = 0;
static unsigned long long stat_connect_failures = 0;
static unsigned long long stat_bytes_c2b = 0;
static unsigned long long stat_bytes_b2c = 0;
static unsigned long long stat_close_reasons[CR_COUNT] = {0};
static unsigned long long duration_ring[RECENT_MAX] = {0};
static size_t duration_count = 0;
static size_t duration_pos = 0;

static unsigned long long now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (unsigned long long)ts.tv_sec * 1000ULL + (unsigned long long)(ts.tv_nsec / 1000000L);
}

typedef struct {
    int front[2];
    int back[MAX_BACKENDS];
    int nback;
    int active[MAX_BACKENDS];
    int healthy[MAX_BACKENDS];
    int next;
    unsigned long long b_total[MAX_BACKENDS];
    unsigned long long b_connect_fail[MAX_BACKENDS];
    unsigned long long b_resets[MAX_BACKENDS];
    unsigned long long b_bytes_c2b[MAX_BACKENDS];
    unsigned long long b_bytes_b2c[MAX_BACKENDS];
} Group;

typedef struct Conn Conn;
typedef struct {
    int kind; /* 0 listener, 1 conn client, 2 conn backend */
    int group;
    int fd;
    Conn *conn;
} FdItem;

struct Conn {
    FdItem c_item;
    FdItem b_item;
    int cfd;
    int bfd;
    int gi;
    int bi;
    int c_read_closed;
    int b_read_closed;
    int c_shut_wr;
    int b_shut_wr;
    int c_ev;
    int b_ev;
    int dead;
    int close_reason;
    int send_errno;
    unsigned long long opened_ms;
    unsigned long long last_activity_ms;
    unsigned long long half_closed_ms;
    unsigned long long c2b_bytes;
    unsigned long long b2c_bytes;
    Conn *prev;
    Conn *next;
    unsigned char cbuf[BUF_SZ];
    unsigned char bbuf[BUF_SZ];
    size_t c_off, c_len;
    size_t b_off, b_len;
};

static Group groups[MAX_GROUPS];
static int ngroups = 0;
static int epfd = -1;
static Conn *conn_head = NULL;
static Conn **dead_list = NULL;
static size_t dead_n = 0, dead_cap = 0;
static const char *stats_path = STATS_PATH_DEFAULT;
static const char *health_path = HEALTH_PATH_DEFAULT;

static void list_add(Conn *c) {
    c->prev = NULL;
    c->next = conn_head;
    if (conn_head) conn_head->prev = c;
    conn_head = c;
}

static void list_remove(Conn *c) {
    if (c->prev) c->prev->next = c->next;
    else if (conn_head == c) conn_head = c->next;
    if (c->next) c->next->prev = c->prev;
    c->prev = c->next = NULL;
}

static void defer_free(Conn *c) {
    if (dead_n == dead_cap) {
        size_t ncap = dead_cap ? dead_cap * 2 : 256;
        Conn **nl = realloc(dead_list, ncap * sizeof(*nl));
        if (!nl) { free(c); return; }
        dead_list = nl;
        dead_cap = ncap;
    }
    dead_list[dead_n++] = c;
}

static void flush_dead(void) {
    for (size_t i = 0; i < dead_n; i++) free(dead_list[i]);
    dead_n = 0;
}

static int set_nonblock(int fd) {
    int fl = fcntl(fd, F_GETFL, 0);
    if (fl < 0) return -1;
    return fcntl(fd, F_SETFL, fl | O_NONBLOCK);
}

static void set_nodelay_keepalive(int fd) {
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof(one));
    int idle = 60, intvl = 15, cnt = 4;
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &intvl, sizeof(intvl));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &cnt, sizeof(cnt));
}

static int ep_mod(int fd, int events, void *ptr) {
    struct epoll_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.events = (uint32_t)events;
    ev.data.ptr = ptr;
    return epoll_ctl(epfd, EPOLL_CTL_MOD, fd, &ev);
}

static void close_conn(Conn *c, int reason) {
    if (!c || c->dead) return;
    c->dead = 1;
    if (reason == CR_NONE) reason = CR_ERROR;
    c->close_reason = reason;
    if (c->cfd >= 0) {
        epoll_ctl(epfd, EPOLL_CTL_DEL, c->cfd, NULL);
        close(c->cfd);
        c->cfd = -1;
    }
    if (c->bfd >= 0) {
        epoll_ctl(epfd, EPOLL_CTL_DEL, c->bfd, NULL);
        close(c->bfd);
        c->bfd = -1;
    }
    if (c->gi >= 0 && c->gi < ngroups && c->bi >= 0 && c->bi < groups[c->gi].nback) {
        Group *g = &groups[c->gi];
        if (g->active[c->bi] > 0) g->active[c->bi]--;
        if (reason == CR_CLIENT_RESET || reason == CR_BACKEND_RESET) g->b_resets[c->bi]++;
    }
    if (stat_active_sessions > 0) stat_active_sessions--;
    stat_closed_sessions++;
    stat_close_reasons[reason]++;
    unsigned long long dur = now_ms() - c->opened_ms;
    duration_ring[duration_pos] = dur;
    duration_pos = (duration_pos + 1) % RECENT_MAX;
    if (duration_count < RECENT_MAX) duration_count++;
    list_remove(c);
    defer_free(c);
}

static void note_half_closed(Conn *c, unsigned long long now) {
    if (c->half_closed_ms == 0) c->half_closed_ms = now;
}

static void update_interest(Conn *c) {
    if (c->dead) return;
    int cev = 0, bev = 0;
    if (!c->c_read_closed && c->c_len < BUF_SZ) cev |= EPOLLIN;
    if (c->b_len > 0) cev |= EPOLLOUT;
    if (!c->b_read_closed && c->b_len < BUF_SZ) bev |= EPOLLIN;
    if (c->c_len > 0) bev |= EPOLLOUT;
    if (cev != c->c_ev) {
        if (ep_mod(c->cfd, cev, &c->c_item) == 0) c->c_ev = cev;
    }
    if (bev != c->b_ev) {
        if (ep_mod(c->bfd, bev, &c->b_item) == 0) c->b_ev = bev;
    }
}

static int flush_buffer(Conn *c, int to_backend) {
    int fd = to_backend ? c->bfd : c->cfd;
    unsigned char *buf = to_backend ? c->cbuf : c->bbuf;
    size_t *off = to_backend ? &c->c_off : &c->b_off;
    size_t *len = to_backend ? &c->c_len : &c->b_len;
    unsigned long long *total = to_backend ? &stat_bytes_c2b : &stat_bytes_b2c;
    int lane_valid = c->gi >= 0 && c->gi < ngroups && c->bi >= 0 && c->bi < groups[c->gi].nback;
    Group *lane = lane_valid ? &groups[c->gi] : NULL;
    while (*len > 0) {
        ssize_t n = send(fd, buf + *off, *len, MSG_NOSIGNAL);
        if (n > 0) {
            *off += (size_t)n;
            *len -= (size_t)n;
            if (*len == 0) *off = 0;
            c->last_activity_ms = now_ms();
            *total += (unsigned long long)n;
            if (lane) {
                if (to_backend) lane->b_bytes_c2b[c->bi] += (unsigned long long)n;
                else lane->b_bytes_b2c[c->bi] += (unsigned long long)n;
            }
        } else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            return 0;
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else {
            c->send_errno = errno;
            return -1;
        }
    }
    return 0;
}

static int flush_c2b(Conn *c) { return flush_buffer(c, 1); }
static int flush_b2c(Conn *c) { return flush_buffer(c, 0); }

static void maybe_shutdown(Conn *c) {
    if (!c->c_shut_wr && c->c_read_closed && c->c_len == 0) {
        shutdown(c->bfd, SHUT_WR);
        c->c_shut_wr = 1;
    }
    if (!c->b_shut_wr && c->b_read_closed && c->b_len == 0) {
        shutdown(c->cfd, SHUT_WR);
        c->b_shut_wr = 1;
    }
    if (c->c_shut_wr && c->b_shut_wr && c->c_len == 0 && c->b_len == 0) {
        close_conn(c, CR_FIN);
    }
}

static int reset_reason(int err) {
    return (err == ECONNRESET || err == EPIPE || err == ECONNABORTED) ? 1 : 0;
}

static void handle_conn(Conn *c, int is_backend, uint32_t events) {
    if (c->dead) return;
    unsigned long long now = now_ms();
    if (events & EPOLLERR) {
        close_conn(c, is_backend ? CR_BACKEND_RESET : CR_CLIENT_RESET);
        return;
    }
    if (!is_backend) {
        if (events & EPOLLIN) {
            while (c->c_len < BUF_SZ) {
                if (c->c_off > 0 && c->c_len > 0) {
                    memmove(c->cbuf, c->cbuf + c->c_off, c->c_len);
                    c->c_off = 0;
                }
                size_t space = BUF_SZ - c->c_len;
                ssize_t n = recv(c->cfd, c->cbuf + c->c_len, space, 0);
                if (n > 0) {
                    c->c_len += (size_t)n;
                    c->last_activity_ms = now;
                    c->c2b_bytes += (unsigned long long)n;
                    if (c->c_len == BUF_SZ) break;
                } else if (n == 0) {
                    c->c_read_closed = 1;
                    note_half_closed(c, now);
                    break;
                } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
                    break;
                } else if (errno == EINTR) {
                    continue;
                } else {
                    close_conn(c, reset_reason(errno) ? CR_CLIENT_RESET : CR_ERROR);
                    return;
                }
            }
        }
        if (events & EPOLLOUT) {
            if (flush_b2c(c) < 0) {
                close_conn(c, reset_reason(c->send_errno) ? CR_CLIENT_RESET : CR_ERROR);
                return;
            }
        }
    } else {
        if (events & EPOLLIN) {
            while (c->b_len < BUF_SZ) {
                if (c->b_off > 0 && c->b_len > 0) {
                    memmove(c->bbuf, c->bbuf + c->b_off, c->b_len);
                    c->b_off = 0;
                }
                size_t space = BUF_SZ - c->b_len;
                ssize_t n = recv(c->bfd, c->bbuf + c->b_len, space, 0);
                if (n > 0) {
                    c->b_len += (size_t)n;
                    c->last_activity_ms = now;
                    c->b2c_bytes += (unsigned long long)n;
                    if (c->b_len == BUF_SZ) break;
                } else if (n == 0) {
                    c->b_read_closed = 1;
                    note_half_closed(c, now);
                    break;
                } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
                    break;
                } else if (errno == EINTR) {
                    continue;
                } else {
                    close_conn(c, reset_reason(errno) ? CR_BACKEND_RESET : CR_ERROR);
                    return;
                }
            }
        }
        if (events & EPOLLOUT) {
            if (flush_c2b(c) < 0) {
                close_conn(c, reset_reason(c->send_errno) ? CR_BACKEND_RESET : CR_ERROR);
                return;
            }
        }
    }
    if (flush_c2b(c) < 0) {
        close_conn(c, reset_reason(c->send_errno) ? CR_BACKEND_RESET : CR_ERROR);
        return;
    }
    if (flush_b2c(c) < 0) {
        close_conn(c, reset_reason(c->send_errno) ? CR_CLIENT_RESET : CR_ERROR);
        return;
    }
    maybe_shutdown(c);
    if (!c->dead) update_interest(c);
}

static int connect_backend_to(Group *g, int idx) {
    int fd = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    struct sockaddr_in sa;
    memset(&sa, 0, sizeof(sa));
    sa.sin_family = AF_INET;
    sa.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    sa.sin_port = htons((uint16_t)g->back[idx]);
    int rc = connect(fd, (struct sockaddr *)&sa, sizeof(sa));
    if (rc < 0) {
        if (errno != EINPROGRESS) {
            close(fd);
            return -1;
        }
        struct pollfd pfd;
        memset(&pfd, 0, sizeof(pfd));
        pfd.fd = fd;
        pfd.events = POLLOUT;
        rc = poll(&pfd, 1, BACKEND_CONNECT_TIMEOUT_MS);
        if (rc <= 0) {
            close(fd);
            return -1;
        }
        int err = 0;
        socklen_t len = sizeof(err);
        if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &len) < 0 || err != 0) {
            close(fd);
            return -1;
        }
    }
    set_nodelay_keepalive(fd);
    return fd;
}

static void accept_conn(int lfd, int gi) {
    Group *g = &groups[gi];
    for (;;) {
        int cfd = accept4(lfd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
        if (cfd < 0) {
            if (errno == EINTR) continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK) return;
            return;
        }
        set_nodelay_keepalive(cfd);
        Conn *c = calloc(1, sizeof(Conn));
        if (!c) { close(cfd); continue; }
        int bfd = -1, bi = -1;
        int tried[MAX_BACKENDS] = {0};
        int any_healthy = 0;
        for (int i = 0; i < g->nback; i++) if (g->healthy[i]) { any_healthy = 1; break; }
        for (int t = 0; t < g->nback; t++) {
            int best = -1, best_active = 0;
            for (int i = 0; i < g->nback; i++) {
                int idx = (g->next + i) % g->nback;
                if (tried[idx]) continue;
                if (any_healthy && !g->healthy[idx]) continue;
                if (best < 0 || g->active[idx] < best_active) { best = idx; best_active = g->active[idx]; }
            }
            if (best < 0) break;
            tried[best] = 1;
            bfd = connect_backend_to(g, best);
            if (bfd >= 0) { bi = best; g->next = (best + 1) % g->nback; break; }
            g->b_connect_fail[best]++;
            stat_connect_failures++;
        }
        if (bfd < 0) { free(c); close(cfd); continue; }
        unsigned long long now = now_ms();
        c->cfd = cfd; c->bfd = bfd; c->gi = gi; c->bi = bi;
        c->opened_ms = now;
        c->last_activity_ms = now;
        c->c_item.kind = 1; c->c_item.group = gi; c->c_item.conn = c;
        c->b_item.kind = 2; c->b_item.group = gi; c->b_item.conn = c;
        g->active[bi]++;
        g->b_total[bi]++;
        stat_total_sessions++;
        stat_active_sessions++;
        list_add(c);
        c->c_ev = EPOLLIN;
        c->b_ev = EPOLLIN;
        struct epoll_event ev;
        memset(&ev, 0, sizeof(ev));
        ev.events = EPOLLIN;
        ev.data.ptr = &c->c_item;
        if (epoll_ctl(epfd, EPOLL_CTL_ADD, cfd, &ev) < 0) {
            close_conn(c, CR_ERROR);
            continue;
        }
        ev.events = EPOLLIN;
        ev.data.ptr = &c->b_item;
        if (epoll_ctl(epfd, EPOLL_CTL_ADD, bfd, &ev) < 0) {
            close_conn(c, CR_ERROR);
            continue;
        }
    }
}

static int make_listener(int port) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in sa;
    memset(&sa, 0, sizeof(sa));
    sa.sin_family = AF_INET;
    sa.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    sa.sin_port = htons((uint16_t)port);
    if (bind(fd, (struct sockaddr *)&sa, sizeof(sa)) < 0) { close(fd); return -1; }
    if (listen(fd, 8192) < 0) { close(fd); return -1; }
    if (set_nonblock(fd) < 0) { close(fd); return -1; }
    return fd;
}

static void load_health(const char *path) {
    FILE *f = fopen(path, "r");
    if (!f) return;
    char line[128];
    while (fgets(line, sizeof(line), f)) {
        int port = 0, ok = 0;
        if (sscanf(line, "%d %d", &port, &ok) != 2) continue;
        for (int i = 0; i < ngroups; i++) {
            for (int j = 0; j < groups[i].nback; j++) {
                if (groups[i].back[j] == port) groups[i].healthy[j] = (ok != 0);
            }
        }
    }
    fclose(f);
}

static void load_config(const char *path) {
    FILE *f = fopen(path, "r");
    if (!f) { perror("open config"); exit(1); }
    char line[4096];
    while (fgets(line, sizeof(line), f)) {
        char *p = line;
        while (*p == ' ' || *p == '\t') p++;
        if (*p == '#' || *p == '\n' || *p == '\0') continue;
        if (ngroups >= MAX_GROUPS) { fprintf(stderr, "too many groups\n"); exit(1); }
        Group *g = &groups[ngroups];
        memset(g, 0, sizeof(*g));
        char *tok = strtok(p, " \t\r\n");
        if (!tok) continue;
        g->front[0] = atoi(tok);
        tok = strtok(NULL, " \t\r\n");
        if (!tok) { fprintf(stderr, "bad config line\n"); exit(1); }
        g->front[1] = atoi(tok);
        while ((tok = strtok(NULL, " \t\r\n"))) {
            if (g->nback >= MAX_BACKENDS) { fprintf(stderr, "too many backends\n"); exit(1); }
            g->back[g->nback++] = atoi(tok);
        }
        if (g->front[0] < 1024 || g->front[1] < 1024 || g->nback < 1) {
            fprintf(stderr, "bad group %d\n", ngroups);
            exit(1);
        }
        for (int i = 0; i < g->nback; i++) g->healthy[i] = 1;
        ngroups++;
    }
    fclose(f);
}

static int cmp_ull(const void *a, const void *b) {
    unsigned long long x = *(const unsigned long long *)a;
    unsigned long long y = *(const unsigned long long *)b;
    return (x > y) - (x < y);
}

static void write_stats(void) {
    char tmp[512];
    snprintf(tmp, sizeof(tmp), "%s.tmp", stats_path);
    FILE *f = fopen(tmp, "w");
    if (!f) return;
    unsigned long long half_closed = 0;
    for (Conn *c = conn_head; c; c = c->next) {
        if (!c->dead && c->half_closed_ms > 0) half_closed++;
    }
    unsigned long long sorted[RECENT_MAX];
    size_t n = duration_count;
    for (size_t i = 0; i < n; i++) sorted[i] = duration_ring[i];
    qsort(sorted, n, sizeof(sorted[0]), cmp_ull);
    unsigned long long p50 = n ? sorted[(n - 1) * 50 / 100] : 0;
    unsigned long long p95 = n ? sorted[(n - 1) * 95 / 100] : 0;
    unsigned long long p99 = n ? sorted[(n - 1) * 99 / 100] : 0;
    unsigned long long dmax = n ? sorted[n - 1] : 0;
    time_t now = time(NULL);
    fprintf(f, "{\n");
    fprintf(f, "  \"generated_at\": %lld,\n", (long long)now);
    fprintf(f, "  \"uptime_sec\": %lld,\n", (long long)(now - stats_started_epoch));
    fprintf(f, "  \"active_sessions\": %llu,\n", stat_active_sessions);
    fprintf(f, "  \"half_closed_sessions\": %llu,\n", half_closed);
    fprintf(f, "  \"total_sessions\": %llu,\n", stat_total_sessions);
    fprintf(f, "  \"closed_sessions\": %llu,\n", stat_closed_sessions);
    fprintf(f, "  \"connect_failures\": %llu,\n", stat_connect_failures);
    fprintf(f, "  \"bytes_client_to_backend\": %llu,\n", stat_bytes_c2b);
    fprintf(f, "  \"bytes_backend_to_client\": %llu,\n", stat_bytes_b2c);
    fprintf(f, "  \"recent_closed_duration_ms\": {\"count\": %zu, \"p50\": %llu, \"p95\": %llu, \"p99\": %llu, \"max\": %llu},\n",
            n, p50, p95, p99, dmax);
    fprintf(f, "  \"close_reasons\": {");
    for (int i = 1; i < CR_COUNT; i++) {
        fprintf(f, "%s\"%s\": %llu", i > 1 ? ", " : "", close_reason_names[i], stat_close_reasons[i]);
    }
    fprintf(f, "},\n");
    fprintf(f, "  \"groups\": [\n");
    for (int i = 0; i < ngroups; i++) {
        Group *g = &groups[i];
        fprintf(f, "    {\"front\": [%d, %d], \"backends\": [", g->front[0], g->front[1]);
        for (int j = 0; j < g->nback; j++) {
            fprintf(f,
                    "%s{\"port\": %d, \"healthy\": %d, \"active\": %d, \"total\": %llu, \"connect_fail\": %llu, \"resets\": %llu, \"bytes_c2b\": %llu, \"bytes_b2c\": %llu}",
                    j > 0 ? ", " : "", g->back[j], g->healthy[j], g->active[j], g->b_total[j],
                    g->b_connect_fail[j], g->b_resets[j], g->b_bytes_c2b[j], g->b_bytes_b2c[j]);
        }
        fprintf(f, "]}%s\n", i + 1 < ngroups ? "," : "");
    }
    fprintf(f, "  ]\n}\n");
    fclose(f);
    rename(tmp, stats_path);
}

static void maintenance(unsigned long long now) {
    Conn *c = conn_head;
    while (c) {
        Conn *next = c->next;
        if (!c->dead && c->half_closed_ms > 0 && now - c->last_activity_ms >= HALF_CLOSE_TIMEOUT_MS) {
            close_conn(c, CR_HALF_CLOSE_TIMEOUT);
        }
        c = next;
    }
}

static void on_signal(int sig) { (void)sig; running = 0; }

int main(int argc, char **argv) {
    if (argc < 2 || argc > 4) { fprintf(stderr, "usage: %s CONFIG [STATS_PATH] [HEALTH_PATH]\n", argv[0]); return 2; }
    if (argc >= 3) stats_path = argv[2];
    if (argc >= 4) health_path = argv[3];
    stats_started_epoch = time(NULL);
    struct rlimit rl = { 1048576, 1048576 };
    setrlimit(RLIMIT_NOFILE, &rl);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    load_config(argv[1]);
    epfd = epoll_create1(EPOLL_CLOEXEC);
    if (epfd < 0) { perror("epoll_create1"); return 1; }
    for (int i = 0; i < ngroups; i++) {
        Group *g = &groups[i];
        for (int j = 0; j < 2; j++) {
            int fd = make_listener(g->front[j]);
            if (fd < 0) {
                perror("listen");
                fprintf(stderr, "failed listening group %d port %d\n", i, g->front[j]);
                return 1;
            }
            FdItem *item = calloc(1, sizeof(FdItem));
            if (!item) return 1;
            item->kind = 0; item->group = i; item->fd = fd;
            struct epoll_event ev;
            memset(&ev, 0, sizeof(ev));
            ev.events = EPOLLIN;
            ev.data.ptr = item;
            if (epoll_ctl(epfd, EPOLL_CTL_ADD, fd, &ev) < 0) { perror("epoll_ctl listen"); return 1; }
        }
    }
    fprintf(stderr, "tunnel-lb v2 listening on %d groups\n", ngroups);
    time_t last_health = 0;
    time_t last_stats = 0;
    struct epoll_event events[MAX_EVENTS];
    while (running) {
        time_t now = time(NULL);
        if (now != last_health) {
            load_health(health_path);
            last_health = now;
        }
        if (now != last_stats) {
            write_stats();
            last_stats = now;
        }
        maintenance(now_ms());
        int n = epoll_wait(epfd, events, MAX_EVENTS, 250);
        if (n < 0) {
            if (errno == EINTR) continue;
            perror("epoll_wait");
            break;
        }
        for (int i = 0; i < n; i++) {
            FdItem *item = (FdItem *)events[i].data.ptr;
            if (!item) continue;
            if (item->kind == 0) {
                accept_conn(item->fd, item->group);
            } else {
                Conn *c = item->conn;
                if (c && !c->dead) handle_conn(c, item->kind == 2, events[i].events);
            }
        }
        flush_dead();
    }
    write_stats();
    return 0;
}
