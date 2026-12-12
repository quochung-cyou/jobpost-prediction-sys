import { UserManager, WebStorageStateStore, type User } from "oidc-client-ts"
import { emit } from "./store"

export type AuthMode = "oidc" | "off" | "none"

export interface AuthConfig {
  mode: "oidc" | "off"
  authority?: string
  client_id?: string
  scope?: string
}

export interface Account {
  name: string
  fullName: string
  email: string
  roles: string[]
}

const APP_ROLES = ["analyst", "policy_admin", "marketplace"]

let mode: AuthMode = "none"
let manager: UserManager | null = null
let user: User | null = null
let renewing: Promise<boolean> | null = null
let sampleAccount: Account | null = null

export function authMode(): AuthMode {
  return mode
}

function appUrl(): string {
  return `${location.origin}${location.pathname}`
}

function decodePayload(jwt: string): Record<string, unknown> {
  try {
    const part = jwt.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")
    const text = new TextDecoder().decode(Uint8Array.from(atob(part.padEnd(part.length + ((4 - (part.length % 4)) % 4), "=")), (c) => c.charCodeAt(0)))
    return JSON.parse(text)
  } catch {
    return {}
  }
}

function setUser(u: User | null): void {
  user = u
  emit("actor")
}

export async function startAuth(config: AuthConfig | null): Promise<void> {
  if (!config || config.mode !== "oidc") {
    mode = "off"
    emit("actor")
    return
  }
  if (!config.authority || !config.client_id) throw new Error("The API asks for a sign-in but names no identity provider (GET v1/auth/config).")
  mode = "oidc"
  manager = new UserManager({
    authority: config.authority,
    client_id: config.client_id,
    redirect_uri: appUrl(),
    post_logout_redirect_uri: appUrl(),
    response_type: "code",
    scope: config.scope || "openid profile",
    automaticSilentRenew: true,
    accessTokenExpiringNotificationTimeInSeconds: 60,
    userStore: new WebStorageStateStore({ store: window.sessionStorage }),
    loadUserInfo: false,
    monitorSession: false,
  })
  manager.events.addUserLoaded((u) => setUser(u))
  manager.events.addUserUnloaded(() => setUser(null))
  manager.events.addSilentRenewError((e) => console.warn("token renewal failed:", e.message))

  const params = new URLSearchParams(location.search)
  if (params.has("state") && (params.has("code") || params.has("error"))) {
    try {
      const u = await manager.signinRedirectCallback()
      const back = (u.state as { hash?: string } | undefined)?.hash || "#/queue"
      history.replaceState(null, "", appUrl() + back)
      setUser(u)
      return
    } catch (e) {
      if (params.has("error")) throw new Error(`Sign-in failed: ${params.get("error_description") || params.get("error")}`)
      console.warn("sign-in callback dropped:", (e as Error).message)
      history.replaceState(null, "", appUrl() + "#/queue")
    }
  }
  let u = await manager.getUser()
  if (u && u.expired) u = (await renew()) ? user : null
  if (!u) {
    await signIn()
    return new Promise(() => {})
  }
  setUser(u)
}

export async function signIn(): Promise<void> {
  if (!manager) return
  await manager.signinRedirect({ state: { hash: location.hash } })
}

export async function signOut(): Promise<void> {
  if (!manager) {
    if (sampleAccount) signInAs(null)
    return
  }
  await manager.signoutRedirect({ post_logout_redirect_uri: appUrl() })
}

export function renew(): Promise<boolean> {
  if (!manager) return Promise.resolve(false)
  renewing ??= manager
    .signinSilent()
    .then((u) => {
      setUser(u)
      return Boolean(u && !u.expired)
    })
    .catch((e: Error) => {
      console.warn("token renewal failed:", e.message)
      return false
    })
    .finally(() => {
      renewing = null
    })
  return renewing
}

export async function accessToken(): Promise<string | null> {
  if (mode !== "oidc" || !user) return null
  if ((user.expires_in ?? 0) < 10) await renew()
  return user?.access_token ?? null
}

export function account(): Account | null {
  if (mode === "off") return { name: "local", fullName: "", email: "", roles: ["policy_admin"] }
  if (mode === "none") return sampleAccount
  if (mode !== "oidc" || !user) return null
  const p = user.profile
  const access = decodePayload(user.access_token) as { realm_access?: { roles?: string[] } }
  const held = access.realm_access?.roles || []
  const roles = APP_ROLES.filter((r) => held.includes(r))
  return {
    name: String(p.preferred_username || p.sub),
    fullName: String(p.name || [p.given_name, p.family_name].filter(Boolean).join(" ") || ""),
    email: String(p.email || ""),
    roles,
  }
}

export function hasRole(role: string): boolean {
  if (mode === "off" || (mode === "none" && !sampleAccount)) return true
  return account()?.roles.includes(role) ?? false
}

export function mayWritePolicies(): boolean {
  return hasRole("policy_admin")
}

export function signInAs(who: { name: string; roles: string[] } | null): void {
  if (mode !== "none") throw new Error("signInAs is for the sample data only; the live API signs in through Keycloak")
  sampleAccount = who ? { name: who.name, fullName: "", email: "", roles: APP_ROLES.filter((r) => who.roles.includes(r)) } : null
  emit("actor")
}

const ROLE_TEXT: Record<string, string> = { analyst: "Analyst", policy_admin: "Policy admin", marketplace: "Marketplace" }

export function roleText(roles: string[]): string {
  return roles.length ? roles.map((r) => ROLE_TEXT[r] || r).join(" · ") : "No role in this app"
}
