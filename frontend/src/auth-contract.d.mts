export type OtpRequest = {
  message: string;
  emailMasked: string;
  phoneMasked: string;
  expiresInMinutes: number;
};

export type OtpVerification =
  | { kind: "challenge"; nextChannel: "email" | "phone" }
  | {
      kind: "authenticated";
      accessToken: string;
      tokenType: "bearer";
      user: Record<string, unknown> & { role: string };
    };

export function parseOtpRequest(payload: unknown): OtpRequest;

export function parseOtpVerification(payload: unknown): OtpVerification;
