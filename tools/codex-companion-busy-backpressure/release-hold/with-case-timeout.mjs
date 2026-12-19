import nativeTest from "node:test";

export const CASE_TIMEOUT_MS = 30000;

// Set a deadline on each registered case, without imposing that deadline on
// the containing file process (Node22 applies the CLI timeout to FileTest too).
export function withCaseTimeout(register) {
  return (name, options, fn) => {
    if (typeof options === "function") {
      fn = options;
      options = {};
    }
    const requested = options?.timeout;
    const timeout = requested == null || requested > CASE_TIMEOUT_MS ? CASE_TIMEOUT_MS : requested;
    return register(name, { ...options, timeout }, fn);
  };
}

export default withCaseTimeout(nativeTest);
