import { Injectable } from '@angular/core';
import { Gap } from '../models/recommendation.model';

export type ExportFormat = 'csv' | 'xlsx';
export type ExportRow = Record<string, string | number>;

@Injectable({
  providedIn: 'root'
})
export class ExportService {

  async exportGaps(gaps: Gap[], format: ExportFormat): Promise<void> {
    const rows: ExportRow[] = gaps.map(g => ({
      'Group': g.groupName,
      'Title': g.name,
      'Year': String(g.year),
      'ID': g.id,
      'Owned': g.owned ? 'Yes' : 'No',
    }));
    return this.exportRows(rows, format, 'gaps-export', 'Gaps');
  }

  async exportRows(rows: ExportRow[], format: ExportFormat, filenamePrefix: string, sheetName: string): Promise<void> {
    // Load the spreadsheet library only when an export runs.
    const XLSX = await import('xlsx');
    const safeRows = format === 'csv' ? rows.map(row => Object.fromEntries(Object.entries(row).map(([column, value]) => [
      column, typeof value === 'string' && /^[\s\uFEFF]*[=+\-@]/.test(value) ? `'${value}` : value,
    ]))) : rows;
    const ws = XLSX.utils.json_to_sheet(safeRows);
    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, sheetName);

    const timestamp = new Date().toISOString().slice(0, 10);
    XLSX.writeFile(wb, `${filenamePrefix}-${timestamp}.${format}`, { bookType: format });
  }
}
