// Presentation only: authorization is verified independently on every server request.
export function preferredSurface({width, mobile, standalone}) {
  return mobile ? "/android/" : "/desktop/";
}
const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
const mobile = /Android|iPhone|iPod|iPad/i.test(navigator.userAgent) ||
  (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
location.replace(preferredSurface({width: innerWidth, mobile, standalone}));
