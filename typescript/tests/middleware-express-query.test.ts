import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import express from "express";
import { once } from "node:events";
import { get, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import type {
  HTTPRequestContext,
  Network,
  PaymentRequirements,
  SchemeNetworkServer,
} from "@x402/core/types";
import { weftPaymentMiddleware } from "../src/facilitator/middleware/express";
import type { WeftRoutesConfig } from "../src/facilitator/middleware/product";

/**
 * Deliberate behaviour: the Express adapter gives Core (and seller callbacks
 * that read the `HTTPRequestContext`) only string and string-array query
 * values. A nested value from the "extended" or a custom query parser is
 * left out.
 */

const NETWORK: Network = "eip155:84532";
const ASSET = "0x036CbD53842c5426634e7929541eC2318f3dCF7e";

const fakeScheme: SchemeNetworkServer = {
  scheme: "exact",
  defaultAssetTransferMethod: "authorization",
  paymentFlows: {
    authorization: { supported: ["authorization"], default: "authorization" },
  },
  async parsePrice() {
    return { amount: "10000", asset: ASSET };
  },
  async enhancePaymentRequirements(requirements: PaymentRequirements) {
    return requirements;
  },
};

interface SeenQuery {
  params: Record<string, string | string[]>;
  filter: string | string[] | undefined;
  tag: string | string[] | undefined;
  q: string | string[] | undefined;
}

const servers: Server[] = [];

beforeEach(() => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            kinds: [{ x402Version: 2, scheme: "exact", network: NETWORK }],
            extensions: [],
            signers: {},
          }),
          { status: 200 },
        ),
    ),
  );
});

afterEach(() => {
  for (const server of servers.splice(0)) server.close();
  vi.unstubAllGlobals();
});

async function seenQuery(
  queryParser:
    | "simple"
    | "extended"
    | ((raw: string) => Record<string, unknown>),
  search: string,
  inspect?: (adapter: HTTPRequestContext["adapter"]) => void,
): Promise<SeenQuery> {
  let seen: SeenQuery | undefined;
  const routes = {
    "GET /v1/search": {
      accepts: {
        scheme: "exact",
        network: NETWORK,
        payTo: "0x0000000000000000000000000000000000000001",
        price: "$0.01",
      },
      // A seller callback that reads the query through the adapter.
      extensions: {
        "acme.query": (context: HTTPRequestContext) => {
          inspect?.(context.adapter);
          seen = {
            params: context.adapter.getQueryParams?.() ?? {},
            filter: context.adapter.getQueryParam?.("filter"),
            tag: context.adapter.getQueryParam?.("tag"),
            q: context.adapter.getQueryParam?.("q"),
          };
          return { info: {} };
        },
      },
    },
  } as WeftRoutesConfig;

  const app = express();
  app.set("query parser", queryParser);
  app.use(
    weftPaymentMiddleware(routes, {
      facilitator: { url: "https://facilitator.test" },
      schemes: [{ network: NETWORK, server: fakeScheme }],
    }),
  );
  const server = app.listen(0, "127.0.0.1");
  servers.push(server);
  await once(server, "listening");
  const { port } = server.address() as AddressInfo;

  const status = await new Promise<number | undefined>((resolve, reject) => {
    get(`http://127.0.0.1:${port}/v1/search?${search}`, (res) => {
      res.resume();
      resolve(res.statusCode);
    }).on("error", reject);
  });
  expect(status).toBe(402);
  if (!seen) throw new Error("the extension callback did not run");
  return seen;
}

describe("Express query values reaching Core", () => {
  it('leaves out nested values from the "extended" parser', async () => {
    const seen = await seenQuery(
      "extended",
      "q=coffee&tag=a&tag=b&filter[price][lte]=5&items[0][id]=1",
    );
    expect(seen.params).toEqual({ q: "coffee", tag: ["a", "b"] });
    expect(seen.q).toBe("coffee");
    expect(seen.tag).toEqual(["a", "b"]);
    expect(seen.filter).toBeUndefined();
  });

  it("leaves out nested values from a custom query parser", async () => {
    const seen = await seenQuery(
      () => ({
        q: "coffee",
        tag: ["a", "b"],
        filter: { price: { lte: "5" } },
        mixed: ["a", { id: "1" }],
      }),
      "ignored=1",
    );
    expect(seen.params).toEqual({ q: "coffee", tag: ["a", "b"] });
    expect(seen.filter).toBeUndefined();
  });

  it("keeps a valid string parameter named __proto__", async () => {
    const simple = await seenQuery("simple", "__proto__=x&q=coffee");
    expect(Object.hasOwn(simple.params, "__proto__")).toBe(true);
    expect(simple.params["__proto__"]).toBe("x");

    // A custom parser with a nested value takes the filtered-copy path.
    const filtered = await seenQuery(
      () => JSON.parse('{"__proto__":"x","q":"coffee","n":{"a":"1"}}'),
      "ignored=1",
    );
    expect(Object.hasOwn(filtered.params, "__proto__")).toBe(true);
    expect(filtered.params["__proto__"]).toBe("x");
    expect(filtered.params).not.toHaveProperty("n");
  });

  it("returns a flat query as the same object, so changes are seen", async () => {
    // Express 5 parses `req.query` on each read; a parser that returns one
    // stable object is the case where identity matters.
    const stable = { q: "coffee" };
    let changed: string | string[] | undefined;
    await seenQuery(() => stable, "q=coffee", (adapter) => {
      const params = adapter.getQueryParams?.() ?? {};
      params.q = "tea";
      changed = adapter.getQueryParam?.("q");
    });
    expect(changed).toBe("tea");
  });

  it("leaves out an array with holes and checks single reads", async () => {
    let mixed: string | string[] | undefined = "not read";
    const seen = await seenQuery(
      // eslint-disable-next-line no-sparse-arrays
      () => ({ q: "coffee", tag: ["a", , "b"], mixed: ["a", { id: "1" }] }),
      "ignored=1",
      (adapter) => {
        mixed = adapter.getQueryParam?.("mixed");
      },
    );
    expect(seen.params).toEqual({ q: "coffee" });
    expect(seen.tag).toBeUndefined();
    expect(mixed).toBeUndefined();
  });

  it("reads the Express 5 query getter once per bulk read", async () => {
    // A parser whose second run returns a number: if the adapter read
    // `req.query` again after the check, the number would get through.
    let runs = 0;
    let runsForOneRead: number | undefined;
    let params: Record<string, string | string[]> | undefined;
    await seenQuery(
      () => ({ q: runs++ % 2 === 0 ? "coffee" : 5 }),
      "q=coffee",
      (adapter) => {
        runs = 0;
        params = adapter.getQueryParams?.();
        runsForOneRead = runs;
      },
    );
    expect(runsForOneRead).toBe(1);
    expect(params).toEqual({ q: "coffee" });
  });
});
