/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_API_BASE_URL?: string
  /** "true" shows the signup link. The API's SIGNUP_ENABLED is the boundary. */
  readonly VITE_SIGNUP_ENABLED?: string
}

interface ImportMeta {
  readonly env: ImportMetaEnv
}
