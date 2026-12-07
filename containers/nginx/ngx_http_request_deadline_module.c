#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>
#if (NGX_HTTP_V2)
#include <ngx_http_v2.h>
#endif


static ngx_int_t ngx_http_request_deadline_init(ngx_conf_t *cf);
static ngx_int_t ngx_http_request_body_add_variable(ngx_conf_t *cf);
static void *ngx_http_request_deadline_create_conf(ngx_conf_t *cf);
static char *ngx_http_request_deadline_merge_conf(ngx_conf_t *cf, void *parent,
    void *child);


static ngx_command_t ngx_http_request_deadline_commands[] = {
    { ngx_string("request_deadline"),
      NGX_HTTP_MAIN_CONF|NGX_HTTP_SRV_CONF|NGX_HTTP_LOC_CONF|NGX_CONF_TAKE1,
      ngx_conf_set_msec_slot,
      NGX_HTTP_LOC_CONF_OFFSET,
      0,
      NULL },

    ngx_null_command
};


static ngx_http_module_t ngx_http_request_deadline_ctx = {
    ngx_http_request_body_add_variable,     /* preconfiguration */
    ngx_http_request_deadline_init,          /* postconfiguration */
    NULL,                                   /* create main configuration */
    NULL,                                   /* init main configuration */
    NULL,                                   /* create server configuration */
    NULL,                                   /* merge server configuration */
    ngx_http_request_deadline_create_conf,   /* create location configuration */
    ngx_http_request_deadline_merge_conf    /* merge location configuration */
};


ngx_module_t ngx_http_request_deadline_module = {
    NGX_MODULE_V1,
    &ngx_http_request_deadline_ctx,
    ngx_http_request_deadline_commands,
    NGX_HTTP_MODULE,
    NULL, NULL, NULL, NULL, NULL, NULL, NULL,
    NGX_MODULE_V1_PADDING
};


static ngx_int_t
ngx_http_request_may_have_body(ngx_http_request_t *r,
    ngx_http_variable_value_t *value, uintptr_t data)
{
    /* nginx sets chunked for HTTP/1 chunked bodies and for HTTP/2 streams
     * that can still carry DATA without Content-Length. */
#if (NGX_HTTP_V2)
    if (r->stream && !r->stream->in_closed) {
        *value = ngx_http_variable_true_value;
        return NGX_OK;
    }
#endif

    if (r->headers_in.content_length_n > 0 || r->headers_in.chunked) {
        *value = ngx_http_variable_true_value;
    } else {
        *value = ngx_http_variable_null_value;
    }

    return NGX_OK;
}


static ngx_int_t
ngx_http_request_body_add_variable(ngx_conf_t *cf)
{
    ngx_str_t             name = ngx_string("request_may_have_body");
    ngx_http_variable_t  *variable;

    variable = ngx_http_add_variable(cf, &name, 0);
    if (variable == NULL) {
        return NGX_ERROR;
    }

    variable->get_handler = ngx_http_request_may_have_body;
    return NGX_OK;
}


static void
ngx_http_request_deadline_expire(ngx_event_t *timer)
{
    ngx_http_request_t  *r = timer->data;
    ngx_connection_t    *c = r->connection;

    ngx_log_error(NGX_LOG_INFO, c->log, 0, "request deadline exceeded");
    ngx_http_finalize_request(r, NGX_HTTP_REQUEST_TIME_OUT);
    ngx_http_run_posted_requests(c);
}


static void
ngx_http_request_deadline_cleanup(void *data)
{
    ngx_event_t  *timer = data;

    if (timer->timer_set) {
        ngx_del_timer(timer);
    }
}


static ngx_int_t
ngx_http_request_deadline_handler(ngx_http_request_t *r)
{
    ngx_msec_t          *deadline;
    ngx_msec_int_t       elapsed;
    ngx_time_t          *now;
    ngx_http_cleanup_t  *cleanup;
    ngx_event_t         *timer;

    deadline = ngx_http_get_module_loc_conf(r, ngx_http_request_deadline_module);
    if (r != r->main || *deadline == 0) {
        return NGX_DECLINED;
    }

    /* Keep the original timer through an internal redirect. */
    for (cleanup = r->cleanup; cleanup; cleanup = cleanup->next) {
        if (cleanup->handler == ngx_http_request_deadline_cleanup) {
            return NGX_DECLINED;
        }
    }

    now = ngx_timeofday();
    elapsed = (ngx_msec_int_t) (now->sec - r->start_sec) * 1000
              + (ngx_msec_int_t) now->msec - (ngx_msec_int_t) r->start_msec;
    if (elapsed > 0 && (ngx_msec_t) elapsed >= *deadline) {
        return NGX_HTTP_REQUEST_TIME_OUT;
    }

    cleanup = ngx_http_cleanup_add(r, sizeof(ngx_event_t));
    if (cleanup == NULL) {
        return NGX_HTTP_INTERNAL_SERVER_ERROR;
    }

    timer = cleanup->data;
    ngx_memzero(timer, sizeof(ngx_event_t));
    timer->data = r;
    timer->handler = ngx_http_request_deadline_expire;
    timer->log = r->connection->log;
    cleanup->handler = ngx_http_request_deadline_cleanup;
    ngx_add_timer(timer, *deadline - (elapsed > 0 ? (ngx_msec_t) elapsed : 0));

    return NGX_DECLINED;
}


static ngx_int_t
ngx_http_request_deadline_init(ngx_conf_t *cf)
{
    ngx_http_core_main_conf_t  *cmcf;
    ngx_http_handler_pt        *handler;

    /* limit_conn runs in preaccess. ngx_http_lua defers its access handler to the
     * end of access, so the deadline covers body reads and AppSec inspection. */
    cmcf = ngx_http_conf_get_module_main_conf(cf, ngx_http_core_module);
    handler = ngx_array_push(&cmcf->phases[NGX_HTTP_ACCESS_PHASE].handlers);
    if (handler == NULL) {
        return NGX_ERROR;
    }

    *handler = ngx_http_request_deadline_handler;
    return NGX_OK;
}


static void *
ngx_http_request_deadline_create_conf(ngx_conf_t *cf)
{
    ngx_msec_t  *deadline;

    deadline = ngx_palloc(cf->pool, sizeof(ngx_msec_t));
    if (deadline != NULL) {
        *deadline = NGX_CONF_UNSET_MSEC;
    }

    return deadline;
}


static char *
ngx_http_request_deadline_merge_conf(ngx_conf_t *cf, void *parent, void *child)
{
    ngx_msec_t  *previous = parent;
    ngx_msec_t  *deadline = child;

    ngx_conf_merge_msec_value(*deadline, *previous, 0);
    return NGX_CONF_OK;
}
