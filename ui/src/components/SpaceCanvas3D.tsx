/**
 * Locked Graphite Studio Backdrop (Linear / Raycast-inspired architectural matte black).
 *
 * Pure CSS layers — zero canvas animation loop, zero CPU/GPU overhead, zero rainbow blobs:
 * - Matte zinc-black base (`#09090b`)
 * - Single soft studio top key-light wash
 * - Precision hairline grid fading softly toward the edges
 * - Ultra-subtle tactile micro-grain
 */
export function SpaceCanvas3D() {
  return (
    <div className="graphite-backdrop" aria-hidden="true">
      <div className="graphite-keylight" />
      <div className="graphite-grid" />
      <div className="graphite-grain" />
    </div>
  );
}
