/** Hand-written types for the dependency-free ESM client. */

export type Extra = Record<string, unknown>;
export type Json = Record<string, unknown>;

export interface Instance {
  name: string | null; vmid: number | null; node: string | null;
  profile: string | null; state: string | null; gpu: unknown; created: string | null;
  extra: Extra; [key: string]: unknown;
}
export interface ExecResult {
  stdout: string; stderr: string; returncode: number; success: boolean;
  vmid: number | null; node: string | null; argv: unknown; kind: string | null;
  name: string | null; extra: Extra; readonly stdoutBytes: Buffer;
  readonly stderrBytes: Buffer; [key: string]: unknown;
}
export interface Volume {
  name: string | null; path: string | null; host_path: string | null;
  instances: unknown; extra: Extra; [key: string]: unknown;
}
export interface Health {
  status: string | null; service: string | null; version: string | null;
  local_node: string | null; nodes: unknown; mode: string | null;
  time: string | null; db: unknown; pve: unknown; extra: Extra; [key: string]: unknown;
}
export interface Token {
  id: number | null; instance: string | null; actions: unknown; targets: unknown;
  expires_at: string | null; note: string | null; extra: Extra; [key: string]: unknown;
}
export interface Exposure {
  name: string | null; instance: string | null; guest_port: number | null;
  listen_port: number | null; address: string | null; listening: unknown;
  extra: Extra; [key: string]: unknown;
}
export interface Operation {
  id: unknown; time: string | null; action: string | null; target: string | null;
  status: string | null; detail: string | null; extra: Extra; [key: string]: unknown;
}
export interface UpdateInfo {
  current: string | null; latest: string | null; available: boolean | null;
  extra: Extra; [key: string]: unknown;
}
export interface Session {
  id: string | null; name: string | null; state: string | null;
  created_at: string | null; extra: Extra; [key: string]: unknown;
}
export interface VolumeAttachment { name: string; path: string; }

export interface RequestOptions {
  body?: Json; params?: Record<string, string | number | boolean>;
  timeout?: number; idempotent?: boolean; retry?: boolean | null;
}
export interface ClientOptions {
  /** HTTP base URL. Exactly one of base_url / socket / provider is required. */
  base_url?: string; baseUrl?: string;
  token?: string;
  /** Unix socket path; authentication is by peer uid, no token needed. */
  socket?: string;
  /** Federation provider name; requests go through /v1/providers/<name>/forward. */
  provider?: string;
  timeout?: number; min_api_version?: string; minApiVersion?: string;
  check?: boolean; retry?: boolean | null; retries?: number;
}

export declare class MvmError extends Error {
  constructor(status: number, code: string | null, message: string,
    payload?: Json | null, method?: string | null, path?: string | null);
  static fromResponse(status: number, payload: unknown,
    method?: string | null, path?: string | null): MvmError;
  status: number; code: string | null; message: string;
  payload: Json | null; method: string | null; path: string | null;
}
export declare class MvmTransportError extends MvmError {
  constructor(message: string, options?: { cause?: unknown; method?: string | null; path?: string | null });
  cause: unknown;
}
export declare class MvmVersionError extends MvmError {
  required: string | null; actual: string | null;
}
export declare class MvmUnsupportedError extends MvmError {}

export interface HealthResource {
  (): Promise<Health>;
  call(): Promise<Health>;
}

export declare class InstancesResource {
  list(options?: { provider?: string }): Promise<Instance[]>;
  get(name: string): Promise<Instance>;
  create(name: string, profile?: string, options?: {
    template?: string; volumes?: Array<VolumeAttachment | string | Json>;
    gpu?: string | boolean; gpu_mode?: string; ip?: string; onboot?: boolean;
    tags?: string[]; cores?: number; memory?: number; start?: boolean; dry_run?: boolean;
  }): Promise<Instance>;
  start(name: string, options?: { retry?: boolean | null }): Promise<Json>;
  stop(name: string, options?: { retry?: boolean | null }): Promise<Json>;
  restart(name: string, options?: { retry?: boolean | null }): Promise<Json>;
  exec(name: string, command: string[], options?: {
    timeout?: number; stdin?: Uint8Array | string; stdinB64?: string;
    retry?: boolean | null; generic?: boolean;
    /** Transport deadline, separate from the guest command timeout. */
    client_timeout?: number; clientTimeout?: number;
  }): Promise<ExecResult>;
  logs(name: string, options?: { lines?: number }): Promise<Json>;
  destroy(name: string, options?: { force?: boolean; dry_run?: boolean }): Promise<Json>;
  agent(name: string): Promise<Json>;
  gpu_mode(name: string, mode: string): Promise<Json>;
}
export declare class VolumesResource {
  list(): Promise<Volume[]>;
  get(name: string): Promise<Volume>;
  create(name: string): Promise<Volume>;
  adopt(source: string, options?: { name?: string }): Promise<Volume>;
  remove(name: string, options?: { force?: boolean; keep_directory?: boolean }): Promise<Json>;
  attach(name: string, instance: string, path?: string, options?: {
    shared?: boolean; no_restart?: boolean;
  }): Promise<Json>;
  detach(name: string, instance?: string | null, options?: { no_restart?: boolean }): Promise<Json>;
}
export declare class TokensResource {
  list(): Promise<Token[]>;
  issue(options: Json): Promise<Json>;
  revoke(tokenId: number): Promise<Json>;
}
export declare class ExposesResource {
  list(): Promise<Exposure[]>;
  create(name: string, instance: string, port: number,
    options?: { listen_port?: number }): Promise<Exposure>;
  remove(name: string): Promise<Json>;
}
export declare class OperationsResource {
  list(limit?: number): Promise<Operation[]>;
}
export declare class UpdateResource {
  check(): Promise<UpdateInfo>;
  apply(options?: { no_restart?: boolean }): Promise<Json>;
}
export declare class NamesResource {
  list(): Promise<Json>; sync(name?: string | null): Promise<Json>;
}
export declare class SessionsResource {
  list(): never; create(...args: unknown[]): never;
  delete(...args: unknown[]): never; attach(...args: unknown[]): never;
}
export declare class NodesResource { list(): Promise<Json>; }
export declare class GpusResource { list(): Promise<Json>; }
export declare class CpuResource {
  sample(node?: string | null, options?: { history?: boolean }): Promise<Json>;
}
export declare class ProfilesResource { list(): Promise<Json>; }
export declare class ProvidersResource { list(): Promise<Json[]>; }
export declare class IpPoolResource { report(): Promise<Json>; }
export declare class GuestsResource { list(): Promise<Json>; }

export declare class MvmClient {
  constructor(options: ClientOptions);
  /** Resolves once the construction-time health check has finished. */
  ready: Promise<Health>;
  apiVersion: string | null;
  health: HealthResource;
  instances: InstancesResource;
  volumes: VolumesResource;
  nodes: NodesResource;
  gpus: GpusResource;
  cpu: CpuResource;
  profiles: ProfilesResource;
  tokens: TokensResource;
  exposes: ExposesResource;
  names: NamesResource;
  sessions: SessionsResource;
  operations: OperationsResource;
  update: UpdateResource;
  providers: ProvidersResource;
  ip_pool: IpPoolResource;
  ipPool: IpPoolResource;
  guests: GuestsResource;
  whoami(): Promise<Json>;
  exec(guest: string, command: string[], options?: {
    timeout?: number; stdin?: Uint8Array | string; retry?: boolean | null;
    client_timeout?: number; clientTimeout?: number;
  }): Promise<ExecResult>;
  logs(guest: string, options?: { lines?: number }): Promise<Json>;
  reconcile(options?: { fix?: boolean; include_remote?: boolean }): Promise<Json>;
  prune(body?: Json): Promise<Json>;
  request(method: string, path: string, options?: RequestOptions): Promise<unknown>;
}

