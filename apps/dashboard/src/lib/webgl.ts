/** Decide whether to render the 3D scene or the 2D fallback. Software renderers (SwiftShader,
 *  llvmpipe, Microsoft Basic Render) cannot hold the frame budget, so they get 2D. */
export type GlSupport = { ok: boolean; reason: string; renderer: string };

const SOFTWARE = /swiftshader|llvmpipe|softpipe|basic render|software/i;

export function classifyRenderer(renderer: string, force = false): GlSupport {
  if (!renderer) return { ok: false, reason: "WebGL unavailable", renderer };
  if (SOFTWARE.test(renderer) && !force) {
    return { ok: false, reason: "software renderer", renderer };
  }
  return { ok: true, reason: "hardware WebGL", renderer };
}

export function detectWebGL(force = false): GlSupport {
  if (typeof document === "undefined") return { ok: false, reason: "server", renderer: "" };
  try {
    const canvas = document.createElement("canvas");
    const gl = (canvas.getContext("webgl2") ?? canvas.getContext("webgl")) as
      | WebGL2RenderingContext | WebGLRenderingContext | null;
    if (!gl) return { ok: false, reason: "WebGL unavailable", renderer: "" };
    const info = gl.getExtension("WEBGL_debug_renderer_info");
    const renderer = String(
      info ? gl.getParameter(info.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER));
    gl.getExtension("WEBGL_lose_context")?.loseContext(); // free the probe context now
    return classifyRenderer(renderer, force);
  } catch {
    return { ok: false, reason: "WebGL error", renderer: "" };
  }
}
