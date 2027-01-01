# NOTICE and LICENSE, made read-only here: --chmod on the final COPY would also
# apply to the directory it creates and lock out the runtime user.
FROM scratch AS legal
COPY --chmod=444 NOTICE LICENSE /legal/

# Ensure selecting a tag that is available for arm64 and amd64
# https://hub.docker.com/r/grafana/grafana/tags
FROM grafana/grafana:13.4.1@sha256:5733544633c2af3000acf7cb689848aaa9a87f8562d15e3f27b3f0f1341263a7

ENV GF_ANALYTICS_REPORTING_ENABLED=false \
    GF_ANALYTICS_CHECK_FOR_UPDATES=false \
    GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false \
    GF_ANALYTICS_FEEDBACK_LINKS_ENABLED=false \
    GF_AUTH_ANONYMOUS_ENABLED=false \
    GF_AUTH_BASIC_ENABLED=false \
    GF_SECURITY_ADMIN_PASSWORD=admin \
    GF_SECURITY_ADMIN_USER=admin \
    GF_SECURITY_ALLOW_EMBEDDING=true \
    GF_SECURITY_DISABLE_GRAVATAR=true \
    GF_DATABASE_HIGH_AVAILABILITY=false \
    GF_USERS_ALLOW_SIGN_UP=false \
    GF_USERS_DEFAULT_LANGUAGE=detect \
    GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH=/dashboards_internal/home.json \
    GF_DATE_FORMATS_USE_BROWSER_LOCALE=true \
    GF_PLUGINS_PREINSTALL_DISABLED=true \
    GF_UNIFIED_ALERTING_ENABLED=false \
    GF_METRICS_ENABLED=false \
    GF_RECORDING_RULES_ENABLED=false \
    GF_CLOUD_MIGRATION_ENABLED=false \
    GF_FEATURE_TOGGLES_provisioning=false \
    GF_FEATURE_TOGGLES_splashScreen=false \
    GF_FEATURE_TOGGLES_dashboardNewLayouts=false \
    DATABASE_PORT=5432 \
    DATABASE_SSL_MODE=disable

COPY --from=legal /legal/ /usr/share/doc/teslamate/

USER root
COPY --chmod=444 grafana/logo.svg /usr/share/grafana/public/build/img/grafana_icon.svg
COPY --chmod=444 grafana/favicon.png /usr/share/grafana/public/build/img/fav32.png
COPY --chmod=444 grafana/xpengmate-hero.jpg /usr/share/grafana/public/img/xpengmate-hero.jpg
COPY --chmod=444 grafana/apple-touch-icon.png /usr/share/grafana/public/build/img/apple-touch-icon.png

# The boot HTML and frontend bundles use different asset paths. Fail the
# build if the pinned frontend ever stops providing its hashed logo.
RUN set -eu; cd /usr/share/grafana/public; \
    cp build/img/grafana_icon.svg img/grafana_icon.svg; \
    cp build/img/fav32.png img/fav32.png; \
    cp build/img/apple-touch-icon.png img/apple-touch-icon.png; \
    for f in build/static/img/grafana_icon.*.svg; do \
        test -f "$f"; cp build/img/grafana_icon.svg "$f"; cmp build/img/grafana_icon.svg "$f"; \
    done

COPY grafana/datasource.yml /etc/grafana/provisioning/datasources/
COPY grafana/dashboards.yml /etc/grafana/provisioning/dashboards/
COPY grafana/dashboards/internal/*.json /dashboards_internal/
COPY grafana/dashboards/reports/*.json /dashboards_reports/
COPY grafana/dashboards/*.json /dashboards/

# The build context comes from a filesystem with restrictive modes, and
# BuildKit's COPY preserves them; Grafana runs as `grafana` and must be able to
# read the provisioning files. Normalise before dropping back.
RUN chmod -R a+rX /dashboards /dashboards_internal /dashboards_reports /usr/share/doc/teslamate && \
    chmod a+r /etc/grafana/provisioning/datasources/datasource.yml /etc/grafana/provisioning/dashboards/dashboards.yml

USER grafana

EXPOSE 3000
