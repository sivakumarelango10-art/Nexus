/** After a choice in a list, bring its detail panel into view when it is off screen (always so
 *  on a phone, where panels are stacked). Does nothing when the panel already shows. */
export function revealPanel(id: string) {
  const panel = document.querySelector(`[data-panel="${id}"]`);
  if (!panel) return;
  const { top } = panel.getBoundingClientRect();
  if (top >= 0 && top < window.innerHeight * 0.6) return;
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  panel.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "start" });
}
