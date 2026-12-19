import { Hono, type MiddlewareHandler } from "hono";
import {
  Hono as Hono5,
  type MiddlewareHandler as MiddlewareHandler5,
} from "hono5";
import { weftPaymentMiddlewareHono } from "@weftlabs/sdk/facilitator/middleware";

const middleware = weftPaymentMiddlewareHono({});
new Hono().use("/paid", middleware);
new Hono5().use("/paid", middleware);
export const hono4: MiddlewareHandler = middleware;
export const hono5: MiddlewareHandler5 = middleware;
