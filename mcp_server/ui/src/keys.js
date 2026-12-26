// Same rules as the web app's src/keys.js. A key press that belongs to an input method (Japanese, Chinese, Korean) is
// marked as composing; Safari ends the composition just before it and tells it only by the key code 229.
const isComposing = (e) => e.isComposing || e.keyCode === 229;
export const isEnter = (e) => e.key === 'Enter' && !isComposing(e);
export const isEscape = (e) => e.key === 'Escape' && !isComposing(e);
