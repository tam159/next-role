declare module "mammoth" {
  export interface ConvertOptions {
    arrayBuffer: ArrayBuffer;
  }
  export interface ConvertToHtmlOptions {
    idPrefix?: string;
    includeEmbeddedStyleMap?: boolean;
  }
  export interface ConvertResult {
    value: string;
    messages: { type: string; message: string }[];
  }
  export function convertToHtml(
    input: ConvertOptions,
    options?: ConvertToHtmlOptions
  ): Promise<ConvertResult>;
  export function extractRawText(options: ConvertOptions): Promise<ConvertResult>;
}
