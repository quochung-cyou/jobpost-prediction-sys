import { useRoute } from "@/hooks/use-route"
import { PolicyList } from "./policy-list"
import { VersionPage } from "./version-page"

export default function PoliciesScreen() {
  const route = useRoute()
  if (route.name !== "policies") return null
  return route.version ? <VersionPage key={route.version} version={route.version} tab={route.tab} /> : <PolicyList />
}
