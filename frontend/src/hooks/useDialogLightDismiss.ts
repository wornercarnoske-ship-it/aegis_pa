import { useEffect, type RefObject } from "react";

/**
 * Fallback for browsers without native `<dialog closedby="any">` support (e.g. Safari).
 * Checks both pointerdown and pointerup outside the dialog bounding rect so dragging
 * text selection outside the dialog never dismisses it accidentally.
 */
export function useDialogLightDismiss(ref: RefObject<HTMLDialogElement | null>, enabled = true) {
  useEffect(() => {
    if (!enabled) return;
    if (typeof HTMLDialogElement !== "undefined" && "closedBy" in HTMLDialogElement.prototype) {
      return;
    }
    const dialog = ref.current;
    if (!dialog) return;

    const isOutside = (e: PointerEvent) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };

    let pressedOutside = false;
    const onDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onUp = (e: PointerEvent) => {
      if (pressedOutside && isOutside(e)) {
        dialog.close();
      }
      pressedOutside = false;
    };

    dialog.addEventListener("pointerdown", onDown);
    dialog.addEventListener("pointerup", onUp);
    return () => {
      dialog.removeEventListener("pointerdown", onDown);
      dialog.removeEventListener("pointerup", onUp);
    };
  }, [ref, enabled]);
}
