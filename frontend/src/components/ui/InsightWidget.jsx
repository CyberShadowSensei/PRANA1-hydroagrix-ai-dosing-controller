import React, { useState, useEffect, useRef } from 'react';
import axios from 'axios';
import { Sparkles, ThermometerSun, Droplets, AlertTriangle, Bug, X, ChevronRight, ChevronDown, ChevronUp, Activity, Zap, ArrowRight, Check } from 'lucide-react';

const InsightWidget = () => {
    const [insights, setInsights] = useState([]);
    const [currentIndex, setCurrentIndex] = useState(0);
    const [isDismissing, setIsDismissing] = useState(false);
    const [isApplying, setIsApplying] = useState(false);
    const [showEvidence, setShowEvidence] = useState(false);
    const [actionFeedback, setActionFeedback] = useState('');
    const currentIndexRef = useRef(0);

    useEffect(() => {
        currentIndexRef.current = currentIndex;
    }, [currentIndex]);

    const fetchInsights = async () => {
        try {
            const res = await axios.get('/api/insights/active');
            const nextInsights = res.data || [];
            setInsights(nextInsights);
            if (currentIndexRef.current >= nextInsights.length) {
                setCurrentIndex(0);
            }
        } catch (error) {
            console.error("Failed to fetch proactive insights:", error);
        }
    };

    useEffect(() => {
        fetchInsights();
        const interval = setInterval(fetchInsights, 30000); // Check every 30s
        return () => clearInterval(interval);
    }, []);

    const removeLocalInsight = (id) => {
        setShowEvidence(false);
        setInsights(prev => {
            const filtered = prev.filter(i => i.id !== id);
            if (currentIndexRef.current >= filtered.length) {
                setCurrentIndex(0);
            }
            return filtered;
        });
    };

    const handleDismiss = async (id) => {
        if (isDismissing) return;
        setIsDismissing(true);
        setActionFeedback('');
        try {
            await axios.post(`/api/insights/${id}/dismiss`);
            removeLocalInsight(id);
        } catch (error) {
            console.error("Failed to dismiss insight:", error);
        } finally {
            setIsDismissing(false);
        }
    };

    const handleApplyAction = async (insight, decision = null) => {
        if (isApplying) return;
        setIsApplying(true);
        setActionFeedback('');
        try {
            const body = decision ? { decision } : {};
            const res = await axios.post(`/api/insights/${insight.id}/apply_action`, body);
            const msg = res?.data?.message || 'Action applied.';
            setActionFeedback(msg);
            removeLocalInsight(insight.id);
        } catch (error) {
            const errMsg = error?.response?.data?.error || 'Failed to apply action.';
            setActionFeedback(errMsg);
            console.error("Failed to apply insight action:", error);
        } finally {
            setIsApplying(false);
        }
    };

    const nextInsight = () => {
        setActionFeedback('');
        setShowEvidence(false);
        setCurrentIndex((prev) => (insights.length > 0 ? (prev + 1) % insights.length : 0));
    };

    if (insights.length === 0) {
        if (!actionFeedback) return null;
        return (
            <div className="mb-6 rounded-xl border border-emerald-500/40 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-200 flex items-center justify-between">
                <span className="flex items-center gap-2"><Check className="w-4 h-4" />{actionFeedback}</span>
                <button onClick={() => setActionFeedback('')} className="text-emerald-300/70 hover:text-white" aria-label="Close notification">
                    <X className="w-4 h-4" />
                </button>
            </div>
        );
    }

    const safeIndex = currentIndex >= 0 && currentIndex < insights.length ? currentIndex : 0;
    const current = insights[safeIndex];
    if (!current) return null;

    const payload = current.action_payload && typeof current.action_payload === 'object'
        ? current.action_payload
        : null;
    const reasoning = payload?.reasoning || null;
    const evidenceEntries = payload?.evidence && typeof payload.evidence === 'object'
        ? Object.entries(payload.evidence).filter(([, v]) => v !== null && v !== undefined && v !== '')
        : [];
    const hasProof = Boolean(reasoning || evidenceEntries.length > 0);

    const getIcon = (title) => {
        const t = (title || '').toLowerCase();
        if (t.includes('hot') || t.includes('temp') || t.includes('evaporat')) return <ThermometerSun className="w-5 h-5" />;
        if (t.includes('nutrient') || t.includes('feed') || t.includes('hungry') || t.includes('ec trial')) return <Zap className="w-5 h-5" />;
        if (t.includes('root') || t.includes('bacteria') || t.includes('abnormal')) return <Bug className="w-5 h-5" />;
        if (t.includes('water') || t.includes('ph') || t.includes('tank')) return <Droplets className="w-5 h-5" />;
        if (t.includes('warning') || t.includes('fault')) return <AlertTriangle className="w-5 h-5" />;
        return <Activity className="w-5 h-5" />;
    };

    const getColors = (severity) => {
        switch (severity) {
            case 'DANGER': return 'from-rose-500/20 to-red-600/20 border-red-500/50 text-red-100';
            case 'WARNING': return 'from-amber-500/20 to-orange-600/20 border-orange-500/50 text-orange-100';
            case 'INFO':
            default: return 'from-blue-500/20 to-indigo-600/20 border-blue-500/50 text-blue-100';
        }
    };

    const formatKey = (key) => key.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());

    const colors = getColors(current.severity);
    const showEcActions = current.action_type === 'SUGGEST_EC_TRIAL' || current.action_type === 'EVALUATE_EC_TRIAL';
    const deltaVal = payload?.delta_ec != null ? Number(payload.delta_ec) : null;
    const deltaLabel = deltaVal != null ? `${deltaVal >= 0 ? '+' : ''}${deltaVal.toFixed(1)} EC` : null;

    return (
        <div className={`relative overflow-hidden rounded-2xl border backdrop-blur-xl bg-gradient-to-br shadow-2xl transition-all duration-500 ${colors} mb-6`}>
            <div className="absolute -inset-1 bg-white/5 blur-xl animate-pulse rounded-2xl pointer-events-none"></div>

            <div className="relative p-5 flex items-start gap-4">
                <div className="flex flex-col items-center gap-2 mt-1">
                    <div className="relative">
                        <div className="absolute inset-0 rounded-full bg-white/20 animate-ping"></div>
                        <div className="relative z-10 p-2 rounded-full bg-white/10 shadow-inner">
                            <Sparkles className="w-6 h-6 text-yellow-300" />
                        </div>
                    </div>
                </div>

                <div className="flex-1">
                    <div className="flex items-center gap-2 mb-1 pr-8">
                        <span className="opacity-80">
                            {getIcon(current.title)}
                        </span>
                        <h3 className="font-semibold text-lg tracking-wide text-white drop-shadow-md">
                            {current.title}
                        </h3>
                        {insights.length > 1 && (
                            <span className="ml-auto text-xs font-medium bg-white/10 px-2 py-1 rounded-full">
                                {safeIndex + 1} / {insights.length}
                            </span>
                        )}
                    </div>

                    <p className="text-sm font-medium leading-relaxed opacity-90 drop-shadow-sm pr-6">
                        {current.message}
                    </p>

                    {payload && showEcActions && (
                        <div className="mt-2 inline-flex items-center gap-2 text-xs font-medium bg-white/10 border border-white/15 rounded-full px-3 py-1">
                            <span>Suggested: {deltaLabel}</span>
                            {payload.suggested_min != null && payload.suggested_max != null && (
                                <span className="opacity-80">({Number(payload.suggested_min).toFixed(2)}–{Number(payload.suggested_max).toFixed(2)} mS/cm)</span>
                            )}
                            {payload.trial_hours && (
                                <span className="opacity-80">· {payload.trial_hours}h trial</span>
                            )}
                        </div>
                    )}

                    <div className="mt-3 flex flex-wrap items-center gap-2">
                        {current.action_type === 'SUGGEST_EC_TRIAL' && (
                            <button
                                onClick={() => handleApplyAction(current, 'apply')}
                                disabled={isApplying}
                                className="px-3 py-1.5 rounded-lg bg-blue-500/80 hover:bg-blue-500 text-white text-xs font-semibold transition-colors disabled:opacity-50"
                            >
                                {isApplying ? 'Applying...' : `Apply ${deltaLabel || '+0.1 EC'} Trial`}
                            </button>
                        )}

                        {current.action_type === 'EVALUATE_EC_TRIAL' && (
                            <>
                                <button
                                    onClick={() => handleApplyAction(current, 'keep')}
                                    disabled={isApplying}
                                    className="px-3 py-1.5 rounded-lg bg-emerald-600/80 hover:bg-emerald-500 text-white text-xs font-semibold transition-colors disabled:opacity-50"
                                >
                                    Keep EC
                                </button>
                                <button
                                    onClick={() => handleApplyAction(current, 'increase')}
                                    disabled={isApplying}
                                    className="px-3 py-1.5 rounded-lg bg-blue-500/80 hover:bg-blue-500 text-white text-xs font-semibold transition-colors disabled:opacity-50"
                                >
                                    Increase +0.1 EC
                                </button>
                                <button
                                    onClick={() => handleApplyAction(current, 'decrease')}
                                    disabled={isApplying}
                                    className="px-3 py-1.5 rounded-lg bg-amber-600/80 hover:bg-amber-500 text-white text-xs font-semibold transition-colors disabled:opacity-50"
                                >
                                    Decrease -0.1 EC
                                </button>
                            </>
                        )}

                        {current.action_type === 'RESET_FAULT' && (
                            <button
                                onClick={() => handleApplyAction(current)}
                                disabled={isApplying}
                                className="px-3 py-1.5 rounded-lg bg-rose-600/80 hover:bg-rose-500 text-white text-xs font-semibold transition-colors disabled:opacity-50"
                            >
                                {isApplying ? 'Resetting...' : 'Reset Pump Fault'}
                            </button>
                        )}

                        {showEcActions && (
                            <a
                                href="/pump?focus=ec"
                                className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg bg-white/10 hover:bg-white/20 text-white text-xs font-semibold transition-colors"
                            >
                                Adjust EC Limits <ArrowRight className="w-3.5 h-3.5" />
                            </a>
                        )}

                        {current.action_type === 'GO_TO_TANKS' && (
                            <a
                                href="/settings"
                                className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg bg-white/10 hover:bg-white/20 text-white text-xs font-semibold transition-colors"
                            >
                                Open Tank Settings <ArrowRight className="w-3.5 h-3.5" />
                            </a>
                        )}

                        {hasProof && (
                            <button
                                onClick={() => setShowEvidence(prev => !prev)}
                                className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-white/5 hover:bg-white/15 border border-white/10 text-xs font-medium text-white/85 transition-colors"
                            >
                                {showEvidence ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
                                {showEvidence ? 'Hide Data Proof' : 'Show Data Proof'}
                            </button>
                        )}

                        {insights.length > 1 && (
                            <button
                                onClick={nextInsight}
                                className="ml-auto text-xs font-semibold uppercase tracking-wider flex items-center gap-1 hover:text-white transition-colors opacity-80 hover:opacity-100"
                            >
                                Next Insight <ChevronRight className="w-4 h-4" />
                            </button>
                        )}
                    </div>

                    {hasProof && showEvidence && (
                        <div className="mt-3 rounded-xl bg-slate-950/50 border border-white/10 p-3 text-xs text-slate-200 space-y-2">
                            {reasoning && (
                                <p className="leading-relaxed">
                                    <span className="font-semibold text-white">Reasoning:</span> {reasoning}
                                </p>
                            )}
                            {evidenceEntries.length > 0 && (
                                <div className="flex flex-wrap gap-1.5">
                                    {evidenceEntries.map(([k, v]) => (
                                        <span key={k} className="px-2 py-0.5 rounded bg-white/10 border border-white/10 font-mono text-[11px]">
                                            {formatKey(k)}: {String(v)}
                                        </span>
                                    ))}
                                </div>
                            )}
                        </div>
                    )}

                    {actionFeedback && (
                        <p className="mt-2 text-xs text-amber-200/90 font-medium">{actionFeedback}</p>
                    )}
                </div>

                <button
                    onClick={() => handleDismiss(current.id)}
                    disabled={isDismissing}
                    className="p-1.5 rounded-full hover:bg-white/10 transition-colors absolute top-4 right-4"
                    aria-label="Dismiss insight"
                >
                    <X className="w-5 h-5 opacity-70 hover:opacity-100" />
                </button>
            </div>
        </div>
    );
};

export default InsightWidget;
