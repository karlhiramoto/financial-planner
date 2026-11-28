// Must execute before `@modelcontextprotocol/ext-apps` (and its bundled `zod` v4) evaluates
// top-level `z.object(...)` schemas. Setting `jitless = true` prevents Zod's `allowsEval()`
// from probing `new Function("")`, which fires a `securitypolicyviolation` (`script-src eval`)
// under Antigravity's strict CSP (`script-src 'unsafe-inline'`, without `'unsafe-eval'`).
interface ZodGlobalConfig {
  jitless?: boolean;
}

const globalWithZod = globalThis as typeof globalThis & {
  __zod_globalConfig?: ZodGlobalConfig;
};
if (!globalWithZod.__zod_globalConfig) {
  globalWithZod.__zod_globalConfig = {};
}
globalWithZod.__zod_globalConfig.jitless = true;
