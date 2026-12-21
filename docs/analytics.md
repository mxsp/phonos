# Analytics and worksheets

Open **Tools → Analytics** in the dashboard or go to `/dashboard#analytics`. Choose **Explore sample data** for a table, a synthetic image and a FASTA example. Switch between them using **Dataset**.

## Try a worksheet

Choose **New sheet**, select A1 and paste the following tab-separated values from a spreadsheet.

```tsv
1	2
3	6
5	10
```

Enter `=AVERAGE(A1:A3)` in C1 and `=STDEV.S(A1:A3)` in C2. The results are 3 and 2. Edit A1 to recalculate both. **Undo** and **Redo** cover the last 20 edits, including block pastes.

Use **Analysis** to plot B against A and expand **Descriptive statistics & linear regression**. The original example has a slope of 2 and an intercept of 0. **Statistics CSV** includes the column summaries and the fit for the current X and Y selections. **Worksheet** returns to the editable grid.

- Formulas accept cell references, rectangular ranges, parentheses, `+`, `-`, `*` and `/`. Supported functions include `SUM`, `COUNT`, `AVERAGE`, `MEDIAN`, `MIN`, `MAX`, `VAR.S` and `STDEV.S`. An initial apostrophe keeps an entry as text.
- An empty or text cell in a range is skipped by numeric functions. A circular reference returns `#CYCLE!`. Invalid addresses return `#REF!`.
- Enter saves and moves down. Tab moves across columns. Esc cancels an edit. Paste a tab-separated rectangle into a selected cell to fill a block.
- The grid supports 10,000 rows, 128 columns and 100,000 total cells. Analysis omits unused blank rows. Filtering and sorting in Analysis leave worksheet addresses unchanged.

## Explore files

Use **Open files**, drag files into Analytics, or choose **Open in Analytics** from a supported project file's context menu. Choose **Copy to sheet** to edit a copy of the filtered rows in their current order. The original measurements remain available in the dataset menu.

| Input | Measurements and controls |
| --- | --- |
| CSV, TSV | Use a header with distinct column names. Search, sort, choose numeric axes and select a point to inspect its row. |
| Browser-decodable images | Inspect an intensity histogram, set a threshold and minimum area, then select **Segment**. Bright includes values at or above the threshold. Dark includes values at or below it. Regions use four-connected pixels. X and Y are zero-based centroid coordinates from the top left. Area is in pixels. Fully transparent pixels are ignored. |
| FASTA | Set a window width, step and alphabet. A smaller step produces overlaps. Positions are 1-based and inclusive. Percentages use the full segment length, including gaps. Auto classifies sequences containing only A, C, G, T, U, N and gap characters as nucleotides. Override the alphabet for ambiguous records. |
| PDB, ENT, mmCIF | Inspect atoms, residue measurements and available backbone angles. The dashboard 3D Visualizer can send its primary structure to Analytics. **Open in 3D** returns the structure to the viewer. |
| V2000 SDF, MOL, MOL2 | Inspect coordinates and available molecule records. SDF property columns use the first line of each property. |

## Read and keep results

Statistics use all filtered numeric observations. Quartiles interpolate at positions `(n − 1) × p` in the sorted zero-based series. Sample variance uses `n − 1`. The least-squares line and Pearson correlation use only rows with numeric values in both selected columns. A dash means the statistic is undefined. Large plots sample points for display. Statistics and CSV exports keep all filtered rows.

Files stay in browser memory during dashboard navigation. Reloading or closing a dataset clears its changes. Export values to CSV, plots to PNG and binary masks to PNG before leaving. Excel exchange uses tab-separated paste and CSV. CSV saves calculated values without formulas or workbook formatting.

The import limits are 20 MiB per file, 8 megapixels per image and 100,000 rows per table. Images use a single browser-decoded frame and 8-bit display intensity. Use calibrated source data for quantitative work that requires higher bit depth or multiple channels.
