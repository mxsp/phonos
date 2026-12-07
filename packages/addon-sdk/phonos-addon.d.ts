// Type definitions for the Phonos Add-on SDK v1 (window.phonos).

export type Permission =
    | 'project:read' | 'jobs:read' | 'jobs:write' | 'files:read' | 'files:write'
    | 'models:read' | 'storage' | 'network';

export interface AddonContext {
    sdk_version: number;
    addon: { source: 'official' | 'custom'; ref: string; id: string; name: string; version: string };
    installation_id: number;
    user: { id: number; username: string };
    project: { id: number; name: string };
    role: string;
    permissions: Permission[];
}

export interface Job {
    job_id: string; name: string | null; model: string; model_name: string; status: string;
    execution_time: number | null; created_at: string; updated_at: string;
    project_id?: number; has_output?: boolean; output_file_name?: string | null;
}

export interface ProjectFile { id: number; name: string; type: string; size: number; created_at: string }

export interface Model {
    id: string; name: string; short_name?: string; description?: string; task?: string;
    input_modes?: string[]; output_extension?: string; parameters: unknown[];
}

export interface PhonosError extends Error { status: number; code: string; data?: unknown }

export interface RequestOptions {
    query?: Record<string, string | number | boolean>;
    body?: unknown;
    responseType?: 'json' | 'text' | 'blob';
    file?: Blob; fileName?: string; fields?: Record<string, string>;
}

export interface Phonos {
    version: 1;
    readonly context: AddonContext | null;
    ready(): Promise<AddonContext>;
    can(permission: Permission): boolean;
    api: {
        request<T = any>(method: string, path: string, opts?: RequestOptions): Promise<T>;
        get<T = any>(path: string, query?: RequestOptions['query']): Promise<T>;
        post<T = any>(path: string, body?: unknown): Promise<T>;
        put<T = any>(path: string, body?: unknown): Promise<T>;
        delete<T = any>(path: string): Promise<T>;
    };
    project: {
        get(): Promise<{ id: number; name: string; description: string | null; job_count: number; file_count: number; member_count: number }>;
        members(): Promise<{ user_id: number; username: string; role: string; joined_at: string }[]>;
    };
    models: { list(): Promise<Model[]> };
    jobs: {
        list(query?: { limit?: number; offset?: number; status?: string }): Promise<{ jobs: Job[]; pagination: { total: number; limit: number; offset: number; has_more: boolean } }>;
        get(id: string): Promise<Job>;
        status(id: string): Promise<{ job_id: string; job_status: string; execution_time: number | null }>;
        submit(job: { model: string; sequence: string; name?: string; params?: Record<string, unknown> }): Promise<Job>;
        cancel(id: string): Promise<unknown>;
        output(id: string): Promise<Blob>;
    };
    files: {
        list(): Promise<ProjectFile[]>;
        download(id: number): Promise<Blob>;
        upload(file: Blob, name?: string): Promise<ProjectFile>;
    };
    storage: {
        keys(): Promise<{ key: string; updated_by: number; updated_at: string }[]>;
        get<T = unknown>(key: string, fallback?: T): Promise<T>;
        set(key: string, value: unknown): Promise<unknown>;
        remove(key: string): Promise<unknown>;
    };
    ui: {
        toast(message: string, kind?: 'info' | 'success' | 'warning' | 'error'): Promise<void>;
        resize(height: number | 'auto'): Promise<void>;
        open(target: 'jobs' | 'files' | 'projects' | { job: string }): Promise<void>;
    };
    on(event: 'theme' | 'context', cb: (data: any) => void): () => void;
    off(event: string, cb: (data: any) => void): void;
}

declare global { interface Window { phonos: Phonos } const phonos: Phonos; }
