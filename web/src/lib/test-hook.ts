import { api, ApiError, getMode } from "./api"
import { signInAs } from "./auth"
import { conflictText } from "./conflicts"
import * as policy from "./policy"
import * as yaml from "./yaml"
import { state } from "./store"

function ready(): boolean {
  return !document.querySelector('[aria-busy="true"]') && Boolean(document.querySelector("[data-screen]"))
}

export function installTestHook(): void {
  const hook = Object.freeze({
    ready,
    api,
    ApiError,
    getMode,
    signInAs,
    conflictText,
    state,
    policy: Object.freeze({ ...policy }),
    yaml: Object.freeze({ ...yaml }),
  })
  Object.defineProperty(window, "__docket", { value: hook, writable: false, configurable: false, enumerable: false })
}
