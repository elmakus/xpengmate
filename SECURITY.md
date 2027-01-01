# Security and private reports

XPengMate’s main web interface has no built-in user login. Restrict it to a trusted private network; when remote access is needed, use an authenticated private connection or a protected TLS gateway. Do not publish the web app, PostgreSQL, broker or provider/settings endpoints directly. Network boundaries do not replace the existing internal API authentication. Keep deployment credentials and data backups private.

Please report XPengMate-specific security concerns privately to the maintainers of the XPengMate repository using a private reporting channel where available. Do not put credentials, tokens, real VINs, coordinates, routes, ZIP files or unredacted request logs in a public issue. TeslaMate’s own security policy applies to TeslaMate, not automatically to this fork.
