import { Alert, Button } from "antd";
import { errorMessage } from "../lib/portal";

export interface ErrorAlertProps {
  error: unknown;
  title?: string;
  onRetry?: () => void;
}

export function ErrorAlert({ error, title = "数据加载失败", onRetry }: ErrorAlertProps) {
  return (
    <Alert
      className="error-alert"
      type="error"
      showIcon
      message={title}
      description={errorMessage(error)}
      action={
        onRetry ? (
          <Button size="small" danger onClick={onRetry}>
            重试
          </Button>
        ) : undefined
      }
    />
  );
}
