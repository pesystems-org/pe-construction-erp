/// <reference types="vite/client" />
/// <reference types="vite-plugin-pwa/client" />

/** App version injected by Vite from package.json at build time. */
declare const __APP_VERSION__: string;

/** ISO timestamp injected by Vite at build time. */
declare const __BUILD_STAMP__: string;

/** Per-build generation id injected by Vite; mirrored into dist/build.json. */
declare const __FRONTEND_SIG__: string;
