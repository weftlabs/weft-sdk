import {
  HTTPProcessResult,
  HTTPRequestContext,
  PaywallConfig,
  PaywallProvider,
  x402ResourceServer,
} from "@x402/core/server";
import { SchemeNetworkServer, Network } from "@x402/core/types";
import { createFacilitatorClient, WeftFacilitatorConfig } from "../client";
import {
  buildFacilitatorAuthHeaders,
  noteMiddlewareConstruction,
  type WeftAdapterName,
} from "./handshake";
import {
  applyProductIdentity,
  WeftProductDeclaration,
  WeftRoutesConfig,
} from "./product";
import { registerDynamicExtensions } from "./extensions";
import {
  paymentResumeCandidate,
  resumePaymentResult,
  type ResumeVerifiedPayment,
} from "./replay";
import { WeftHTTPResourceServer } from "./settlement";

/**
 * Floor between background facilitator re-sync attempts.
 *
 * Without it, a sustained facilitator outage on a busy server couples retry
 * (and warn) volume to request rate: a refused connection settles in
 * milliseconds, so every protected request would launch a fresh `/supported`
 * call for the whole outage. One attempt per floor interval bounds both.
 */
const FACILITATOR_SYNC_RETRY_FLOOR_MS = 30_000;

/**
 * Settings both payment middlewares share. Not exported from the package:
 * each framework's public config extends it and redeclares `schemes` with
 * its own registration type, so a consumer can augment one without the
 * other.
 */
export interface WeftMiddlewareConfigBase extends WeftProductDeclaration {
  /**
   * The seller's Weft API key.
   *
   * Authenticates the facilitator calls that need it: `X-API-Key` on
   * `/settle` — which the facilitator requires, or every settlement 401s —
   * and `Authorization: Bearer <key>` on the construction-time `/supported`
   * handshake, which is how the dashboard learns an SDK is deployed before
   * any payment. Optional, but a seller who omits it must supply their own
   * `facilitator.createAuthHeaders` or settlement fails.
   */
  apiKey?: string;
  facilitator?: WeftFacilitatorConfig;
  schemes?: readonly { network: Network; server: SchemeNetworkServer }[];
  paywallConfig?: PaywallConfig;
  paywall?: PaywallProvider;
  syncFacilitatorOnStart?: boolean;
  /** Restore durably bound verified inputs for settlement replay. */
  resumeVerifiedPayment?: ResumeVerifiedPayment;
}

/**
 * Build the resource server for one middleware instance and the request
 * processing up to Core's result. Everything after the result (responses,
 * settlement, cancellation, error handling) stays in each framework adapter.
 *
 * @param adapterName - The framework, for the handshake headers
 * @param routes - Route configuration
 * @param configOrNull - Facilitator, scheme, paywall and product identity settings
 * @returns The HTTP resource server and the per-request processing step
 */
export function createPaymentGate(
  adapterName: WeftAdapterName,
  routes: WeftRoutesConfig,
  configOrNull?: WeftMiddlewareConfigBase | null,
) {
  // JavaScript callers may pass null; the factories always accepted it.
  const config = configOrNull ?? {};
  noteMiddlewareConstruction();
  const facilitatorClient = createFacilitatorClient(
    config.facilitator,
    buildFacilitatorAuthHeaders(adapterName, config.apiKey, config),
  );
  const resourceServer = new x402ResourceServer(facilitatorClient);
  registerDynamicExtensions(resourceServer, routes);

  if (config.schemes) {
    config.schemes.forEach(({ network, server: schemeServer }) => {
      resourceServer.register(network, schemeServer);
    });
  }

  const httpServer = new WeftHTTPResourceServer(
    resourceServer,
    applyProductIdentity(routes, config),
  );

  if (config.paywall) {
    httpServer.registerPaywallProvider(config.paywall);
  }

  // The construction-time facilitator sync doubles as the identity handshake,
  // so its failure modes are held to handshake rules: it must never crash the
  // process (a rejection with no handler attached would, under Node's default
  // unhandled-rejection policy) and must never brick the middleware. The
  // returned promise therefore cannot reject, and a failed sync is retried in
  // the background off later protected requests until one attempt succeeds.
  const syncOnStart = config.syncFacilitatorOnStart ?? true;
  let facilitatorSynced = false;
  let syncInFlight: Promise<void> | null = null;
  let lastFailedSyncAt = 0;

  const syncFacilitator = (): Promise<void> => {
    syncInFlight ??= httpServer
      .initialize()
      .then(
        () => {
          facilitatorSynced = true;
        },
        (error: unknown) => {
          lastFailedSyncAt = Date.now();
          console.warn(
            "[weft] facilitator sync failed; payment-protected routes " +
              "degrade until a later attempt succeeds: " +
              (error instanceof Error ? error.message : String(error)),
          );
        },
      )
      .finally(() => {
        syncInFlight = null;
      });
    return syncInFlight;
  };

  let bootSync: Promise<void> | null = syncOnStart ? syncFacilitator() : null;

  return {
    httpServer,

    /** Call only after `httpServer.requiresPayment(context)` is true. */
    async process(context: HTTPRequestContext): Promise<HTTPProcessResult> {
      if (bootSync) {
        // The pre-existing first-request barrier: with a healthy facilitator
        // this resolves once and never runs again. It cannot throw.
        await bootSync;
        bootSync = null;
      }
      if (
        syncOnStart &&
        !facilitatorSynced &&
        Date.now() - lastFailedSyncAt >= FACILITATOR_SYNC_RETRY_FLOOR_MS
      ) {
        // Heal a failed boot sync without delaying anyone: the retry is kicked
        // fire-and-forget (one in flight at most, one attempt per floor
        // interval) and this request proceeds.
        void syncFacilitator();
      }

      const resumeCandidate = paymentResumeCandidate(context);
      const resumedPayment = resumeCandidate
        ? await config.resumeVerifiedPayment?.(context, resumeCandidate)
        : undefined;
      return resumedPayment
        ? resumePaymentResult(resourceServer, resumedPayment, context)
        : await httpServer.processHTTPRequest(context, config.paywallConfig);
    },
  };
}
