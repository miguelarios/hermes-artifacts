#!/bin/sh
# Fill the templates from settings, then hand over to nginx. ROLE picks the origin
# this container serves. Values land in nginx config, CSP headers and JavaScript, so
# anything outside a strict character set is refused.
set -eu
fail() { echo "hermes-artifacts: $1" >&2; exit 1; }
check() { # name, value, extended regex for the whole value
    [ -n "$2" ] || fail "$1 is required"
    [ "$(printf '%s' "$2" | wc -l)" -eq 0 ] || fail "$1 must be a single line"
    printf '%s\n' "$2" | grep -Eqx -- "$3" || fail "$1 is not valid"
}
origin='https?://([a-z0-9.-]+|\[[0-9a-f:]+\])(:[0-9]{1,5})?'
APP_ORIGIN=${APP_ORIGIN:-}; CONTENT_ORIGIN=${CONTENT_ORIGIN:-}
check APP_ORIGIN "${APP_ORIGIN%/}" "$origin"; APP_ORIGIN=${APP_ORIGIN%/}
check CONTENT_ORIGIN "${CONTENT_ORIGIN%/}" "$origin"; CONTENT_ORIGIN=${CONTENT_ORIGIN%/}
host() { printf '%s' "$1" | sed -E 's#^https?://##; s#:[0-9]+$##'; }
[ "$(host "$APP_ORIGIN")" != "$(host "$CONTENT_ORIGIN")" ] || fail "CONTENT_ORIGIN must use a different host than APP_ORIGIN"

out=/tmp/hermes
rm -rf "$out"; mkdir -p "$out/conf.d" "$out/njs" "$out/brand" "$out/assets"
cidrs=
case ${ROLE:-} in
app)
    check OWNER_LOGIN "${OWNER_LOGIN:-}" '[A-Za-z0-9._+@-]+'
    check INTERNAL_CIDRS "${INTERNAL_CIDRS:-}" '[0-9A-Fa-f.:/, ]+'
    for c in $(printf '%s' "$INTERNAL_CIDRS" | tr ',' ' '); do
        case $c in */0 | */00*) fail "INTERNAL_CIDRS: a /0 network would make every visitor internal" ;; esac
        cidrs="$cidrs $c 1;"
    done
    [ -n "$cidrs" ] || fail "INTERNAL_CIDRS is required"
    ;;
content) ;;
*) fail "ROLE must be app or content" ;;
esac

fill() {
    sed -e "s#@APP_ORIGIN@#$APP_ORIGIN#g" -e "s#@CONTENT_ORIGIN@#$CONTENT_ORIGIN#g" \
        -e "s#@OWNER_LOGIN@#${OWNER_LOGIN:-}#g" -e "s#@INTERNAL_CIDRS@#$cidrs#g" "/srv/templates/$1" >"$2"
}
fill "$ROLE.conf" "$out/conf.d/default.conf"
fill hermes.js "$out/njs/hermes.js"
fill bridge.js "$out/assets/bridge.js"
# BRAND_DIR may override either image; the defaults ship with the image.
for f in hermes.png apple-touch-icon.png; do
    if [ -f "${BRAND_DIR:-/brand}/$f" ]; then cp "${BRAND_DIR:-/brand}/$f" "$out/brand/$f"; else cp "/srv/brand/$f" "$out/brand/$f"; fi
    cp "$out/brand/$f" "$out/assets/$f"
done
cp /srv/ui/pele.js "$out/assets/pele.js"
nginx -t -q
exec "$@"
