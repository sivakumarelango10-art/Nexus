import { redirect } from "next/navigation";

/** AI providers now live in Integrations, with the other connections and their tests. */
export default function Providers() {
  redirect("/integrations");
}
