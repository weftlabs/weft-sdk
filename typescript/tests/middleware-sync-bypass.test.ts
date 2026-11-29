import { describe, it, expect, vi, afterEach } from "vitest";
import type { Network } from "@x402/core/types";
import { weftPaymentMiddleware } from "../src/facilitator/middleware/express";
import { weftPaymentMiddlewareHono } from "../src/facilitator/middleware/hono";
import type { WeftRoutesConfig } from "../src/facilitator/middleware/product";

/**
 * An unprotected route must reach `next()` in the same synchronous call as
 * the middleware: no boot-sync barrier and no extra microtask. The hang
 * tests check that requests make progress; this checks same-stack timing.
 */

const NETWORK: Network = "eip155:84532";

const routes: WeftRoutesConfig = {
  "GET /paid": {
    accepts: {
      scheme: "exact",
      network: NETWORK,
      payTo: "0x0000000000000000000000000000000000000001",
      price: "$0.01",
    },
  },
};

// A boot sync that never settles: anything that waits for it never runs.
const config = { facilitator: { url: "https://facilitator.test" } };

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("unprotected routes bypass the payment gate synchronously", () => {
  it("Express calls next() before the middleware call returns", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => {})));
    const middleware = weftPaymentMiddleware(routes, config);
    let nextCalled = false;
    void middleware(
      {
        method: "GET",
        path: "/free",
        protocol: "https",
        headers: {},
        query: {},
        header: () => undefined,
      } as never,
      {} as never,
      () => {
        nextCalled = true;
      },
    );
    expect(nextCalled).toBe(true);
  });

  it("Hono calls next() before the middleware call returns", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => {})));
    const middleware = weftPaymentMiddlewareHono(routes, config);
    let nextCalled = false;
    void middleware(
      {
        req: {
          method: "GET",
          path: "/free",
          url: "https://api.test/free",
          header: () => undefined,
          query: () => ({}),
          json: async () => undefined,
        },
      } as never,
      async () => {
        nextCalled = true;
      },
    );
    expect(nextCalled).toBe(true);
  });

  it("both factories accept a null config, as before the gate", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => {})));
    expect(typeof weftPaymentMiddleware(routes, null as never)).toBe(
      "function",
    );
    expect(typeof weftPaymentMiddlewareHono(routes, null as never)).toBe(
      "function",
    );
  });
});
