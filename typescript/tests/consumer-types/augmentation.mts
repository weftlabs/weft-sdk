// Part 3: a consumer augments the public SchemeRegistration. Today the
// augmentation applies to the Express config only; a plain registration
// must still compile in the Hono config. Resolves dist/*.d.mts.
import type {
  Network,
  SchemeNetworkServer,
  SchemeRegistration,
  WeftExpressMiddlewareConfig,
  WeftHonoMiddlewareConfig,
} from "@weftlabs/sdk/facilitator/middleware";

declare module "@weftlabs/sdk/facilitator/middleware" {
  interface SchemeRegistration {
    requiredVendorSetting: string;
  }
}

declare const network: Network;
declare const server: SchemeNetworkServer;
const scheme: SchemeRegistration = {
  network,
  server,
  requiredVendorSetting: "on",
};
export const expressConfig: WeftExpressMiddlewareConfig = {
  schemes: [scheme],
};
export const honoConfig: WeftHonoMiddlewareConfig = {
  schemes: [{ network, server }],
};

// The Express config's own registration type carries the augmentation:
// reading the vendor field through it must compile.
type ExpressRegistration = NonNullable<
  WeftExpressMiddlewareConfig["schemes"]
>[number];
export const vendorSetting = (registration: ExpressRegistration): string =>
  registration.requiredVendorSetting;
