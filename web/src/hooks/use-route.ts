import * as React from "react"
import { currentRoute, onRoute, parseHash, type Route } from "@/lib/router"

export function useRoute(): Route {
  const [route, setRoute] = React.useState<Route>(() => currentRoute() ?? parseHash())
  React.useEffect(() => onRoute((r) => setRoute(r)), [])
  return route
}
