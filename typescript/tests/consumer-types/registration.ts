// Strict consumer compile check. Every statement here must compile.
// Resolves `@weftlabs/sdk` to dist/*.d.ts through the package exports.
import express, { type RequestHandler } from "express";
import { Hono, type MiddlewareHandler } from "hono";
import type { OutgoingHttpHeaders } from "node:http";
import {
  weftPaymentMiddleware,
  weftPaymentMiddlewareHono,
} from "@weftlabs/sdk/facilitator/middleware";

const routes = {};

// Part 1: framework registration with no cast.
express().use(weftPaymentMiddleware(routes));
express().use("/paid", weftPaymentMiddleware(routes));
new Hono().use("/paid", weftPaymentMiddlewareHono(routes));
export const asExpress: RequestHandler = weftPaymentMiddleware(routes);
export const asHono: MiddlewareHandler = weftPaymentMiddlewareHono(routes);

// Part 2: a direct caller or test double typed to the 0.32.15 surface.
interface LegacyRequest {
  method: string;
  path: string;
  protocol: string;
  headers: Record<string, string | string[] | undefined>;
  query: Record<string, string | string[] | undefined>;
  body?: unknown;
  header(name: string): string | string[] | undefined;
}

interface LegacyResponse {
  status(code: number): LegacyResponse;
  setHeader(
    name: string,
    value: string | number | readonly string[],
  ): LegacyResponse;
  getHeaders(): OutgoingHttpHeaders;
  removeHeader(name: string): void;
  send(body: unknown): LegacyResponse;
  json(body: unknown): LegacyResponse;
  statusCode: number;
  writeHead: (...args: unknown[]) => LegacyResponse;
  write: (...args: unknown[]) => boolean;
  end: (...args: unknown[]) => LegacyResponse;
  flushHeaders: () => void;
}

declare const legacyReq: LegacyRequest;
declare const legacyRes: LegacyResponse;
void weftPaymentMiddleware(routes)(legacyReq, legacyRes, () => {});
