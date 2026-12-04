import type { LoginResult, UserInfo } from "@wscf/shared";

export const TOKEN_KEY = "wscf.portal.token";
export const USER_KEY = "wscf.portal.user";

export function getToken(): string | null {
  try {
    return window.localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function getUser(): UserInfo | null {
  try {
    const raw = window.localStorage.getItem(USER_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as UserInfo;
    if (!parsed || typeof parsed !== "object" || !parsed.police_id) return null;
    return parsed;
  } catch {
    return null;
  }
}

export function saveSession(result: LoginResult): void {
  try {
    window.localStorage.setItem(TOKEN_KEY, result.token);
    window.localStorage.setItem(USER_KEY, JSON.stringify(result.user));
  } catch {
    // localStorage 不可用时静默降级（仅当前会话有效）
  }
}

export function clearSession(): void {
  try {
    window.localStorage.removeItem(TOKEN_KEY);
    window.localStorage.removeItem(USER_KEY);
  } catch {
    // ignore
  }
}

export function isLoggedIn(): boolean {
  return Boolean(getToken());
}

/** 设备改绑需要 root / leader 角色。 */
export function canBindDevices(user: UserInfo | null): boolean {
  return user?.role === "root" || user?.role === "leader";
}
