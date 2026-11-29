/**
 * 基础设施层 - Axios HTTP 客户端配置
 */
import axios from 'axios';

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function readableText(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

/** Read FastAPI errors and the older Skill response envelope without displaying raw response data. */
export function apiErrorMessage(
  error: unknown,
  fallback: string,
  { showClientMessage = false }: { showClientMessage?: boolean } = {},
): string {
  const response = isRecord(error) ? error.response : undefined;
  if (!isRecord(response)) {
    return showClientMessage && error instanceof Error && readableText(error.message) ? error.message : fallback;
  }
  const data = response.data;
  if (!isRecord(data)) return fallback;

  const detail = data.detail;
  if (readableText(detail)) return detail;
  if (Array.isArray(detail)) {
    const messages = detail.filter(isRecord).map(issue => issue.msg).filter(readableText);
    if (messages.length) return messages.join(' / ');
  }
  const errorBody = isRecord(detail) ? detail.error : data.error;
  return isRecord(errorBody) && readableText(errorBody.message) ? errorBody.message : fallback;
}

export const apiClient = axios.create({
  baseURL: '/api',
  timeout: 10000,
  headers: {
    'Content-Type': 'application/json',
  },
});

// 请求拦截器
apiClient.interceptors.request.use(
  (config) => {
    // 可以在这里添加认证 token
    return config;
  },
  (error) => {
    return Promise.reject(error);
  }
);

// 响应拦截器
apiClient.interceptors.response.use(
  (response) => response,
  (error) => {
    console.error('API Error:', error);
    return Promise.reject(error);
  }
);
