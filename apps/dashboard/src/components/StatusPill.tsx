export function StatusPill({ value }: { value: string | null | undefined }) {
  const v = value ?? "unknown";
  return <span className={`pill pill-${v.replace(/[^a-z_]/gi, "")}`}>{v.replace(/_/g, " ")}</span>;
}
