import { connect, getActor, getMode, setActor } from "./api"
import { account } from "./auth"
import { emit, loadPolicies } from "./store"

export async function boot(): Promise<void> {
  await connect()
  emit("mode")
  await loadPolicies().catch(() => null)
}

export function actorName(): string {
  if (getMode() === "live") return account()?.name || ""
  return getActor()
}

export function actAs(name: string): void {
  setActor(name)
  emit("actor")
}
