import assert from "node:assert/strict";
import test from "node:test";
import { holdRendersDuringPresses, scheduleRender, setRender } from "../dist/web/src/client/rerender.js";

class Button extends EventTarget {
    closest() { return this; }
}

function renderFixture(t) {
    const button = new Button();
    const window = new EventTarget();
    const frames = [];
    const browser = {
        window, document: new EventTarget(), Element: Button,
        requestAnimationFrame: (callback) => frames.push(callback),
    };
    const originals = Object.keys(browser).map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]);
    Object.assign(globalThis, browser);
    let renders = 0;
    const renderFrame = () => {
        for (const callback of frames.splice(0)) callback();
        return renders;
    };
    setRender(() => { renders += 1; });
    holdRendersDuringPresses(button);
    t.after(() => {
        window.dispatchEvent(new Event("blur"));
        renderFrame();
        for (const [key, descriptor] of originals) {
            if (descriptor) Object.defineProperty(globalThis, key, descriptor);
            else delete globalThis[key];
        }
    });
    return { button, window, renderFrame };
}

function dispatch(target, type, fields) {
    target.dispatchEvent(Object.assign(new Event(type), fields));
}

for (const modifier of ["metaKey", "ctrlKey", "altKey"]) {
    test(`#2112 a shortcut with ${modifier} does not hold a redraw`, (t) => {
        const { button, renderFrame } = renderFixture(t);
        dispatch(button, "keydown", { key: "Enter", [modifier]: true });
        scheduleRender();
        assert.equal(renderFrame(), 1);
    });
}

test("#2112 Meta keyup releases a redraw even when the Space keyup was lost", (t) => {
    const { button, window, renderFrame } = renderFixture(t);
    dispatch(button, "keydown", { key: " ", code: "Space" });
    scheduleRender();
    assert.equal(renderFrame(), 0);
    dispatch(window, "keyup", { key: "Meta", code: "MetaLeft" });
    assert.equal(renderFrame(), 1);
});

test("#2112 a primary pointerdown outside the app clears a stale keyboard hold", (t) => {
    const { button, window, renderFrame } = renderFixture(t);
    dispatch(button, "keydown", { key: "Enter" });
    scheduleRender();
    assert.equal(renderFrame(), 0);
    dispatch(window, "pointerdown", { isPrimary: true, button: 0, pointerId: 1 });
    assert.equal(renderFrame(), 1);
});
