(function (global) {
    const buildTimeOrigin = null; // __FRESH_MART_API_ORIGIN__
    const deploymentOrigin = buildTimeOrigin;
    const hostname = global.location.hostname;
    const isLocalFrontend =
        hostname === "localhost" || hostname === "127.0.0.1";
    const configuredOrigin =
        global.FRESH_MART_API_ORIGIN || deploymentOrigin;
    const localOrigin = hostname === "localhost"
        ? "http://localhost:8000"
        : "http://127.0.0.1:8000";
    const apiOrigin =
        configuredOrigin || (isLocalFrontend ? localOrigin : null);

    if (typeof apiOrigin !== "string" || !apiOrigin.trim()) {
        throw new Error(
            "FRESH_MART_API_ORIGIN must be configured for this deployment."
        );
    }

    let parsedOrigin;
    try {
        parsedOrigin = new URL(apiOrigin.trim().replace(/\/+$/, ""));
    } catch {
        throw new Error("FRESH_MART_API_ORIGIN must be a valid URL.");
    }

    const isLoopbackBackend = [
        "localhost",
        "127.0.0.1",
        "[::1]"
    ].includes(parsedOrigin.hostname);
    if (
        !["http:", "https:"].includes(parsedOrigin.protocol) ||
        parsedOrigin.username ||
        parsedOrigin.password ||
        parsedOrigin.pathname !== "/" ||
        parsedOrigin.search ||
        parsedOrigin.hash ||
        (!isLocalFrontend &&
            (parsedOrigin.protocol !== "https:" || isLoopbackBackend))
    ) {
        throw new Error(
            "FRESH_MART_API_ORIGIN must be an HTTPS API origin in production."
        );
    }

    global.FRESH_MART_API_ORIGIN = parsedOrigin.origin;
})(window);
