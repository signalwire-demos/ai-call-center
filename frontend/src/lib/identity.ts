/**
 * How a user's identity is shown on screen.
 *
 * A hosted-demo visitor is provisioned with a synthetic address on the
 * reserved `.invalid` TLD (`owner@ws-812.demo.invalid`, or `demo07@demo.invalid`
 * on the older seat path) and the internal role name `visitor`. Neither is
 * meant for reading: showing a stranger that address tells them nothing about
 * the product and reads like something leaked, and a chip saying "visitor"
 * describes our authorization model rather than their session.
 *
 * The synthetic suffix is the marker rather than `runtimeConfig.demo_mode`,
 * because this is a property of the identity, not of the deployment: an
 * operator signed in normally on a demo deployment should still see their own
 * real address.
 */

const DEMO_EMAIL_SUFFIX = '.demo.invalid';

export function isDemoIdentity(email?: string | null): boolean {
  return !!email?.endsWith(DEMO_EMAIL_SUFFIX);
}

/** The address, or a friendly stand-in for a provisioned demo identity. */
export function displayEmail(email?: string | null): string | undefined {
  if (!email) return undefined;
  return isDemoIdentity(email) ? 'Demo session' : email;
}

/**
 * The role, or a friendly stand-in. Takes the email too: the role alone
 * cannot distinguish a demo visitor from a genuine one, and only the
 * synthetic address proves this identity was provisioned rather than created.
 */
export function displayRole(
  email?: string | null,
  role?: string | null,
): string | undefined {
  if (isDemoIdentity(email)) return 'Guest access';
  return role ?? undefined;
}

/** Avatar letter. Falls back to a neutral glyph rather than a random hex digit. */
export function identityInitial(email?: string | null): string {
  if (isDemoIdentity(email)) return 'D';
  return email?.charAt(0).toUpperCase() || '?';
}
