import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Button, Card, Space, Table, Tag, Tooltip, message } from 'antd';
import {
  DownloadOutlined,
  TableOutlined,
  WarningOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import { downloadDatasetCsvApi, getDatasetPageApi } from '@/api/endpoints';
import { extractErrorMessage } from '@/api/client';
import type { DatasetHandle } from '@/types';

interface DataTableProps {
  dataset: DatasetHandle;
}

function formatCellValue(value: unknown): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'number') {
    if (Number.isInteger(value)) return value.toLocaleString('zh-CN');
    return Number(value.toFixed(4)).toLocaleString('zh-CN', {
      maximumFractionDigits: 4,
    });
  }
  if (typeof value === 'boolean') return value ? '是' : '否';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

export function DataTable({ dataset }: DataTableProps) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(10);
  const [exporting, setExporting] = useState(false);

  const { data, isLoading, isError } = useQuery({
    queryKey: ['dataset-page', dataset.dataset_id, page, pageSize],
    queryFn: () => getDatasetPageApi(dataset.dataset_id, page, pageSize),
    retry: 1,
    staleTime: 60_000,
  });

  const columnsList = useMemo(() => {
    if (data?.columns && data.columns.length > 0) return data.columns;
    if (dataset.columns && dataset.columns.length > 0) return dataset.columns;
    if (dataset.preview_rows && dataset.preview_rows.length > 0) {
      return Object.keys(dataset.preview_rows[0]);
    }
    return [];
  }, [data?.columns, dataset.columns, dataset.preview_rows]);

  const rows = useMemo(() => {
    const raw = data?.rows ?? (isError || isLoading ? dataset.preview_rows ?? [] : []);
    return raw.map((row, idx) => ({
      __rowKey: `${page}-${idx}`,
      ...row,
    }));
  }, [data?.rows, dataset.preview_rows, isError, isLoading, page]);

  const total = data?.total ?? dataset.row_count ?? rows.length;
  const truncated = data?.truncated ?? dataset.truncated ?? false;

  const antColumns: ColumnsType<Record<string, unknown>> = useMemo(
    () =>
      columnsList.map((col) => ({
        title: (
          <span className="bi-mono" style={{ fontSize: 12 }}>
            {col}
          </span>
        ),
        dataIndex: col,
        key: col,
        ellipsis: { showTitle: false },
        render: (val: unknown) => {
          const text = formatCellValue(val);
          return (
            <Tooltip title={text.length > 24 ? text : undefined}>
              <span
                style={{
                  fontVariantNumeric: 'tabular-nums',
                  fontSize: 12.5,
                }}
              >
                {text}
              </span>
            </Tooltip>
          );
        },
      })),
    [columnsList],
  );

  const handleDownloadCsv = async () => {
    setExporting(true);
    try {
      await downloadDatasetCsvApi(dataset.dataset_id);
      message.success('CSV 导出已开始');
    } catch (err) {
      message.error(extractErrorMessage(err, 'CSV 导出失败'));
    } finally {
      setExporting(false);
    }
  };

  return (
    <Card
      size="small"
      style={{
        marginTop: 10,
        borderRadius: 12,
        borderColor: '#e5e9f2',
        boxShadow: '0 1px 2px rgba(15, 23, 42, 0.04)',
      }}
      title={
        <Space size={8} wrap>
          <TableOutlined style={{ color: '#2563eb' }} />
          <span style={{ fontWeight: 600, fontSize: 13.5 }}>查询结果数据集</span>
          <Tag color="blue" style={{ marginInlineEnd: 0, fontSize: 11 }}>
            共 {total.toLocaleString('zh-CN')} 行
          </Tag>
          {truncated && (
            <Tooltip title="结果已达到安全 LIMIT 钳制上限，完整数据可细化筛选条件后查询">
              <Tag
                color="warning"
                icon={<WarningOutlined />}
                style={{ marginInlineEnd: 0, fontSize: 11 }}
              >
                已截断
              </Tag>
            </Tooltip>
          )}
          <span className="bi-mono" style={{ fontSize: 11, color: '#94a3b8' }}>
            {dataset.dataset_id.slice(0, 12)}
          </span>
        </Space>
      }
      extra={
        <Button
          size="small"
          className="no-print"
          icon={<DownloadOutlined />}
          loading={exporting}
          onClick={handleDownloadCsv}
        >
          导出 CSV
        </Button>
      }
    >
      <Table
        size="small"
        rowKey="__rowKey"
        columns={antColumns}
        dataSource={rows}
        loading={isLoading && rows.length === 0}
        scroll={{ x: 'max-content' }}
        pagination={{
          current: page,
          pageSize,
          total,
          size: 'small',
          showSizeChanger: true,
          pageSizeOptions: [10, 20, 50],
          showTotal: (t) => `共 ${t} 条`,
          onChange: (nextPage, nextSize) => {
            setPage(nextPage);
            setPageSize(nextSize);
          },
        }}
      />
    </Card>
  );
}
