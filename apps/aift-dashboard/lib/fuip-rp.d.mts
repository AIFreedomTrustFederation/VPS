export interface RpConfig {
 enabled: boolean; origin: string; path: string; redirectUri: string; title: string;
 clientId: string; clientSecret: string; resourceServerId: string; resourceSecret: string;
 sessionKey: string; audience: string; tenant: string; resource: string; scope: string;
}
export function runFederationRp(request: Request, config: RpConfig | null,
 transport: (request: Request) => Promise<Response>,
 readResource: (input: {access: string; subject: string; grant: Record<string, unknown>}) => Promise<string[]>): Promise<Response>;
