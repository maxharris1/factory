import { colors, group, state as baseState, step, title } from "../view.mjs";

export { colors, group, step, title };

export const state = (v) =>
  v.state === "waiting-external"
    ? `waiting-external, ${v.counts.declines} declined`
    : baseState(v);
