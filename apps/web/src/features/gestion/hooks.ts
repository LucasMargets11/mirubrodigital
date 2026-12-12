import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { ApiError } from '@/lib/api/client';

import {
    createMovement,
    createProduct,
    createProductCategory,
    createSale,
    fetchCommercialSettings,
    fetchSaleRules,
    fetchInventorySummary,
    fetchInventoryValuation,
    fetchLowStockAlerts,
    fetchOutOfStockAlerts,
    fetchProductCategories,
    fetchProducts,
    fetchRecentInventoryMovements,
    fetchRecentSales,
    fetchSale,
    fetchSales,
    fetchSalesTodaySummary,
    fetchStockLevels,
    fetchStockMovements,
    fetchTopSellingProducts,
    updateCommercialSettings,
    updateProduct,
    updateProductCategory,
    createQuote,
    fetchQuote,
    fetchQuotes,
    markQuoteAccepted,
    markQuoteRejected,
    markQuoteSent,
    updateQuote,
    fetchBusinessBillingProfile,
    updateBusinessBillingProfile,
    fetchBusinessBranding,
    updateBusinessBranding,
    uploadBusinessLogo,
    fetchDocumentSeries,
    createDocumentSeries,
    updateDocumentSeries,
    deleteDocumentSeries,
    setDocumentSeriesDefault,
    fetchBusinessEntitlements,
    fetchOrders,
    fetchOrder,
    createOrder,
    confirmOrder,
    cancelOrder,
    markOrderInPreparation,
    markOrderReady,
    deliverOrder,
    registerOrderPayment,
} from './api';
import type { RegisterOrderPaymentPayload } from './api';
import type {
    CommercialSettings,
    SaleRules,
    InventoryValuationFilters,
    ProductPayload,
    OrdersFilters,
    SalePayload,
    SalesFilters,
    StockMovementPayload,
    InventorySummaryStats,
    QuotePayload,
    QuotesFilters,
    BusinessBillingProfilePayload,
    BusinessBrandingPayload,
    DocumentSeriesPayload,
} from './types';

const productsBaseKey = ['gestion', 'products'];
const categoriesBaseKey = ['gestion', 'categories'];
const stockBaseKey = ['gestion', 'stock'];
const movementsBaseKey = ['gestion', 'movements'];
const salesBaseKey = ['gestion', 'sales'];
const quotesBaseKey = ['gestion', 'quotes'];
const valuationBaseKey = ['gestion', 'inventory', 'valuation'];
const dashboardBaseKey = ['gestion', 'dashboard'];
const settingsBaseKey = ['gestion', 'commercial-settings'];
const saleRulesKey = ['gestion', 'sale-rules'];

export function useProducts(search: string, includeInactive: boolean, category?: string | null, options?: { enabled?: boolean }) {
    return useQuery({
        queryKey: [...productsBaseKey, { search, includeInactive, category }],
        queryFn: () => fetchProducts({ search, includeInactive, category }),
        enabled: options?.enabled ?? true,
    });
}

export function useCreateProduct() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: ProductPayload) => createProduct(payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: productsBaseKey });
            queryClient.invalidateQueries({ queryKey: stockBaseKey });
            queryClient.invalidateQueries({ queryKey: valuationBaseKey });
        },
    });
}

export function useUpdateProduct() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: ({ id, payload }: { id: string; payload: Partial<ProductPayload> }) => updateProduct(id, payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: productsBaseKey });
            queryClient.invalidateQueries({ queryKey: stockBaseKey });
            queryClient.invalidateQueries({ queryKey: valuationBaseKey });
        },
    });
}

// Category hooks
export function useProductCategories(search: string = '', includeInactive: boolean = false, options?: { enabled?: boolean }) {
    return useQuery({
        queryKey: [...categoriesBaseKey, { search, includeInactive }],
        queryFn: () => fetchProductCategories({ search, includeInactive }),
        enabled: options?.enabled ?? true,
    });
}

export function useCreateProductCategory() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: { name: string }) => createProductCategory(payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: categoriesBaseKey });
        },
    });
}

export function useUpdateProductCategory() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: ({ id, payload }: { id: string; payload: { name?: string; is_active?: boolean } }) => 
            updateProductCategory(id, payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: categoriesBaseKey });
            queryClient.invalidateQueries({ queryKey: productsBaseKey });
        },
    });
}

export function useStockLevels(search: string, status: string, category?: string | null) {
    return useQuery({
        queryKey: [...stockBaseKey, { search, status, category }],
        queryFn: () => fetchStockLevels({ search, status, category }),
    });
}

export function useStockMovements(productId?: string) {
    return useQuery({
        queryKey: [...movementsBaseKey, { productId }],
        queryFn: () => fetchStockMovements({ product_id: productId, limit: 50 }),
    });
}

export function useCreateMovement() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: StockMovementPayload) => createMovement(payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: stockBaseKey });
            queryClient.invalidateQueries({ queryKey: movementsBaseKey });
            queryClient.invalidateQueries({ queryKey: valuationBaseKey });
        },
    });
}

export function useSales(filters: SalesFilters, options?: { enabled?: boolean }) {
    return useQuery({
        queryKey: [...salesBaseKey, { 
            search: filters.search,
            status: filters.status,
            payment_method: filters.payment_method,
            date_from: filters.date_from,
            date_to: filters.date_to,
        }],
        queryFn: () => fetchSales(filters),
        ...options,
    });
}

export function useSale(saleId?: string) {
    return useQuery({
        queryKey: [...salesBaseKey, saleId],
        queryFn: () => fetchSale(saleId as string),
        enabled: Boolean(saleId),
    });
}

export function useCreateSale() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: SalePayload) => createSale(payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: salesBaseKey });
            queryClient.invalidateQueries({ queryKey: stockBaseKey });
            queryClient.invalidateQueries({ queryKey: movementsBaseKey });
            queryClient.invalidateQueries({ queryKey: valuationBaseKey });
        },
    });
}

export function useInventoryValuation(filters: InventoryValuationFilters) {
    return useQuery({
        queryKey: [...valuationBaseKey, filters],
        queryFn: () => fetchInventoryValuation(filters),
    });
}

export function useInventorySummary(options?: { initialData?: InventorySummaryStats | null; enabled?: boolean }) {
    return useQuery({
        queryKey: [...dashboardBaseKey, 'inventory-summary'],
        queryFn: () => fetchInventorySummary(),
        enabled: options?.enabled ?? true,
        initialData: options?.initialData ?? undefined,
        staleTime: 60_000,
    });
}

export function useLowStockPreview(limit = 5, enabled = true) {
    return useQuery({
        queryKey: [...dashboardBaseKey, 'low-stock', { limit }],
        queryFn: () => fetchLowStockAlerts({ limit, ordering: 'qty' }),
        enabled,
        staleTime: 60_000,
    });
}

export function useOutOfStockPreview(limit = 5, enabled = true) {
    return useQuery({
        queryKey: [...dashboardBaseKey, 'out-of-stock', { limit }],
        queryFn: () => fetchOutOfStockAlerts({ limit, ordering: 'qty' }),
        enabled,
        staleTime: 60_000,
    });
}

export function useRecentInventoryMovements(limit = 5, enabled = true) {
    return useQuery({
        queryKey: [...dashboardBaseKey, 'movements', { limit }],
        queryFn: () => fetchRecentInventoryMovements(limit),
        enabled,
        staleTime: 60_000,
    });
}

export function useSalesTodaySummary(enabled = true) {
    return useQuery({
        queryKey: [...dashboardBaseKey, 'sales-today'],
        queryFn: () => fetchSalesTodaySummary(),
        enabled,
        staleTime: 60_000,
    });
}

export function useRecentSales(limit = 5, enabled = true) {
    return useQuery({
        queryKey: [...dashboardBaseKey, 'recent-sales', { limit }],
        queryFn: () => fetchRecentSales(limit),
        enabled,
        staleTime: 60_000,
    });
}

export function useTopSellingProducts(range = '7d', limit = 5, enabled = true) {
    return useQuery({
        queryKey: [...dashboardBaseKey, 'top-products', { range, limit }],
        queryFn: () => fetchTopSellingProducts({ range, limit }),
        enabled,
        staleTime: 120_000,
    });
}

type CommercialSettingsQueryOptions = {
    enabled?: boolean;
    skipIfForbidden?: boolean;
};

function isForbiddenError(error: unknown): error is ApiError {
    if (error instanceof ApiError) {
        return error.status === 403;
    }
    if (typeof error === 'object' && error !== null && 'status' in error) {
        return (error as { status?: number }).status === 403;
    }
    return false;
}

export function useCommercialSettingsQuery(options?: CommercialSettingsQueryOptions) {
    return useQuery<CommercialSettings | null>({
        queryKey: settingsBaseKey,
        queryFn: async () => {
            try {
                return await fetchCommercialSettings();
            } catch (error) {
                if (options?.skipIfForbidden && isForbiddenError(error)) {
                    return null;
                }
                throw error;
            }
        },
        enabled: options?.enabled ?? true,
        staleTime: 60_000,
        refetchOnWindowFocus: options?.skipIfForbidden ? false : undefined,
        retry: (failureCount, error) => {
            if (options?.skipIfForbidden && isForbiddenError(error)) {
                return false;
            }
            return failureCount < 3;
        },
    });
}

/**
 * Reglas de venta en lectura para quien vende (Caja incluida). No requiere
 * `manage_commercial_settings`; el servidor vuelve a validar cada venta.
 */
export function useSaleRulesQuery(options?: { enabled?: boolean }) {
    return useQuery<SaleRules>({
        queryKey: saleRulesKey,
        queryFn: fetchSaleRules,
        enabled: options?.enabled ?? true,
        staleTime: 60_000,
    });
}

export function useUpdateCommercialSettingsMutation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: Partial<CommercialSettings>) => updateCommercialSettings(payload),
        onMutate: async (payload) => {
            await queryClient.cancelQueries({ queryKey: settingsBaseKey });
            const previous = queryClient.getQueryData<CommercialSettings>(settingsBaseKey);
            queryClient.setQueryData<CommercialSettings>(settingsBaseKey, (current) => ({
                ...(current ?? ({} as CommercialSettings)),
                ...payload,
            }));
            return { previous };
        },
        onError: (_error, _payload, context) => {
            if (context?.previous) {
                queryClient.setQueryData(settingsBaseKey, context.previous);
            }
        },
        onSuccess: (data) => {
            queryClient.setQueryData(settingsBaseKey, data);
        },
        onSettled: () => {
            queryClient.invalidateQueries({ queryKey: settingsBaseKey });
            queryClient.invalidateQueries({ queryKey: saleRulesKey });
        },
    });
}

// Quotes (Presupuestos)
export function useQuotes(filters: QuotesFilters) {
    return useQuery({
        queryKey: [...quotesBaseKey, {
            search: filters.search,
            status: filters.status,
            date_from: filters.date_from,
            date_to: filters.date_to,
            ordering: filters.ordering,
        }],
        queryFn: () => fetchQuotes(filters),
    });
}

export function useQuote(quoteId?: string) {
    return useQuery({
        queryKey: [...quotesBaseKey, quoteId],
        queryFn: () => fetchQuote(quoteId as string),
        enabled: Boolean(quoteId),
    });
}

export function useCreateQuote() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: QuotePayload) => createQuote(payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: quotesBaseKey });
        },
    });
}

export function useUpdateQuote() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: ({ id, payload }: { id: string; payload: Partial<QuotePayload> }) => updateQuote(id, payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: quotesBaseKey });
        },
    });
}

export function useMarkQuoteSent() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (quoteId: string) => markQuoteSent(quoteId),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: quotesBaseKey });
        },
    });
}

export function useMarkQuoteAccepted() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (quoteId: string) => markQuoteAccepted(quoteId),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: quotesBaseKey });
        },
    });
}

export function useMarkQuoteRejected() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (quoteId: string) => markQuoteRejected(quoteId),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: quotesBaseKey });
        },
    });
}

// Dashboard-specific quote helpers (cached, share key with normal quote fetches)

export function usePendingQuotesSummary(enabled = true) {
    return useQuery({
        queryKey: [...dashboardBaseKey, 'pending-quotes-summary'],
        queryFn: async () => {
            const data = await fetchQuotes({ status: 'draft,sent' });
            return { count: data.count };
        },
        enabled,
        staleTime: 60_000,
    });
}

export function useRecentQuotes(limit = 5, enabled = true) {
    return useQuery({
        queryKey: [...dashboardBaseKey, 'recent-quotes', { limit }],
        queryFn: async () => {
            const data = await fetchQuotes({ ordering: '-created_at' });
            return data.results.slice(0, limit);
        },
        enabled,
        staleTime: 60_000,
    });
}

// Business Configuration Hooks

const businessBillingProfileKey = ['businessBillingProfile'] as const;
const businessBrandingKey = ['businessBranding'] as const;
const documentSeriesKey = ['documentSeries'] as const;

export function useBusinessBillingProfileQuery() {
    return useQuery({
        queryKey: businessBillingProfileKey,
        queryFn: fetchBusinessBillingProfile,
        staleTime: 120_000,
    });
}

export function useUpdateBusinessBillingProfileMutation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: BusinessBillingProfilePayload) => updateBusinessBillingProfile(payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: businessBillingProfileKey });
        },
    });
}

export function useBusinessBrandingQuery() {
    return useQuery({
        queryKey: businessBrandingKey,
        queryFn: fetchBusinessBranding,
        staleTime: 120_000,
    });
}

export function useUpdateBusinessBrandingMutation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: BusinessBrandingPayload) => updateBusinessBranding(payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: businessBrandingKey });
        },
    });
}

export function useUploadBusinessLogoMutation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: ({ file, type }: { file: File; type: 'horizontal' | 'square' }) => uploadBusinessLogo(file, type),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: businessBrandingKey });
        },
    });
}

export function useDocumentSeriesQuery() {
    return useQuery({
        queryKey: documentSeriesKey,
        queryFn: fetchDocumentSeries,
        staleTime: 60_000,
    });
}

export function useCreateDocumentSeriesMutation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (payload: DocumentSeriesPayload) => createDocumentSeries(payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: documentSeriesKey });
        },
    });
}

export function useUpdateDocumentSeriesMutation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: ({ seriesId, payload }: { seriesId: string; payload: Partial<DocumentSeriesPayload> }) =>
            updateDocumentSeries(seriesId, payload),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: documentSeriesKey });
        },
    });
}

export function useDeleteDocumentSeriesMutation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (seriesId: string) => deleteDocumentSeries(seriesId),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: documentSeriesKey });
        },
    });
}

export function useSetDocumentSeriesDefaultMutation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (seriesId: string) => setDocumentSeriesDefault(seriesId),
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: documentSeriesKey });
        },
    });
}

const entitlementsKey = ['business', 'entitlements'];

export function useEntitlements() {
    const { data, isLoading, error } = useQuery({
        queryKey: entitlementsKey,
        queryFn: fetchBusinessEntitlements,
        staleTime: 5 * 60 * 1000, // Cache por 5 minutos
    });

    return {
        entitlements: data?.entitlements ?? [],
        plan: data?.plan,
        addons: data?.addons ?? [],
        hasEntitlement: (code: string) => data?.entitlements?.includes(code) ?? false,
        isLoading,
        error,
    };
}

// Orders Hooks

export function usePendingOrdersSummary(enabled = true) {
    return useQuery({
        queryKey: [...dashboardBaseKey, 'pending-orders-summary'],
        queryFn: async () => {
            const data = await fetchOrders({ status: 'pending_confirmation,confirmed,in_preparation' });
            return { count: data.count };
        },
        enabled,
        staleTime: 60_000,
    });
}

export function useOrders(filters: OrdersFilters = {}, options: { enabled?: boolean } = {}) {
    return useQuery({
        queryKey: ['orders', filters],
        queryFn: () => fetchOrders(filters),
        enabled: options.enabled,
    });
}

export function useOrder(id: string) {
    return useQuery({
        queryKey: ['order', id],
        queryFn: () => fetchOrder(id),
        enabled: !!id,
    });
}

export function useCreateOrder() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: createOrder,
        onSuccess: () => {
            queryClient.invalidateQueries({ queryKey: ['orders'] });
        },
    });
}

export function useConfirmOrder() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: confirmOrder,
        onSuccess: (data: any) => {
            queryClient.invalidateQueries({ queryKey: ['orders'] });
            queryClient.invalidateQueries({ queryKey: ['order', data.id] });
        },
    });
}

export function useCancelOrder() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: cancelOrder,
        onSuccess: (data: any) => {
             queryClient.invalidateQueries({ queryKey: ['orders'] });
             queryClient.invalidateQueries({ queryKey: ['order', data.id] });
        },
    });
}

export function useMarkOrderPreparation() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: markOrderInPreparation,
        onSuccess: (data: any) => {
            queryClient.invalidateQueries({ queryKey: ['order', data.id] });
        },
    });
}

export function useMarkOrderReady() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: markOrderReady,
        onSuccess: (data: any) => {
            queryClient.invalidateQueries({ queryKey: ['order', data.id] });
        },
    });
}

export function useDeliverOrder() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: deliverOrder,
        onSuccess: (data: any) => {
            queryClient.invalidateQueries({ queryKey: ['order', data.id] });
            queryClient.invalidateQueries({ queryKey: ['orders'] });
        },
    });
}

export function useRegisterOrderPayment() {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: ({ id, payload, idempotencyKey }: { id: string; payload: RegisterOrderPaymentPayload; idempotencyKey: string }) =>
            registerOrderPayment(id, payload, idempotencyKey),
        onSuccess: (data: any) => {
            queryClient.invalidateQueries({ queryKey: ['order', data.id] });
            queryClient.invalidateQueries({ queryKey: ['orders'] });
        },
    });
}
