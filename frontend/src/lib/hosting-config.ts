const localApi = "http://127.0.0.1:8000";
const authority = /^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const gatewayToken = /^[A-Za-z0-9_-]{43,128}$/;

function httpsOrigin(value: string | undefined, name: string) {
  if (!value?.startsWith("https://") || !authority.test(value.slice(8))) {
    throw new Error(`${name} must be an exact HTTPS origin.`);
  }
  const url = new URL(value);
  if (url.origin !== value) throw new Error(`${name} must be an exact HTTPS origin.`);
  return url;
}

export function loadHostingConfig(env = process.env) {
  if (["NEXT_PUBLIC_HOSTED_API_ORIGIN", "NEXT_PUBLIC_HOSTED_GATEWAY_TOKEN",
    "NEXT_PUBLIC_DATABASE_URL", "NEXT_PUBLIC_GROQ_API_KEY"].some((name) => env[name] !== undefined)) {
    throw new Error("Upstream and service credentials must use server-only environment variables.");
  }
  const mode = env.NEXT_PUBLIC_APP_MODE ?? "local";
  if (mode === "local") {
    if (env.VERCEL === "1" || env.HOSTED_API_ORIGIN || env.HOSTED_GATEWAY_TOKEN) {
      throw new Error("Hosted deployments require NEXT_PUBLIC_APP_MODE=hosted.");
    }
    if (env.NEXT_PUBLIC_API_BASE_URL !== undefined && env.NEXT_PUBLIC_API_BASE_URL !== localApi) {
      throw new Error("The local API base must be http://127.0.0.1:8000.");
    }
    return { mode } as const;
  }
  if (mode !== "hosted") throw new Error("NEXT_PUBLIC_APP_MODE must be local or hosted.");
  if (env.NEXT_PUBLIC_API_BASE_URL !== undefined) {
    throw new Error("Hosted mode requires NEXT_PUBLIC_API_BASE_URL to be unset.");
  }
  const frontend = httpsOrigin(env.FRONTEND_ORIGIN, "FRONTEND_ORIGIN");
  const upstream = httpsOrigin(env.HOSTED_API_ORIGIN, "HOSTED_API_ORIGIN");
  if (frontend.host === upstream.host) throw new Error("The hosted API must use a distinct authority.");
  const token = env.HOSTED_GATEWAY_TOKEN;
  if (!token || token.trim() !== token || !gatewayToken.test(token)) {
    throw new Error("Hosted mode requires a valid HOSTED_GATEWAY_TOKEN.");
  }
  return { mode, frontend, upstream, token } as const;
}
