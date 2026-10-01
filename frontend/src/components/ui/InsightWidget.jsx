import React, { useState, useEffect } from 'react';
import axios from 'axios';
import { Sparkles, ThermometerSun, Droplets, AlertTriangle, Bug, X, ChevronRight, Activity, Zap } from 'lucide-react';

const InsightWidget = () => {
    const [insights, setInsights] = useState([]);
    const [currentIndex, setCurrentIndex] = useState(0);
    const [isDismissing, setIsDismissing] = useState(false);

    const fetchInsights = async () => {
        try {
            const res = await axios.get('/api/insights/active');
            setInsights(res.data || []);
            if (currentIndex >= (res.data || []).length) {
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

    const handleDismiss = async (id) => {
        if (isDismissing) return;
        setIsDismissing(true);
        try {
            await axios.post(`/api/insights/${id}/dismiss`);
            // Optimistic UI update
            setInsights(prev => prev.filter(i => i.id !== id));
            if (currentIndex >= insights.length - 1) {
                setCurrentIndex(0);
            }
        } catch (error) {
            console.error("Failed to dismiss insight:", error);
        } finally {
            setIsDismissing(false);
        }
    };

    const nextInsight = () => {
        setCurrentIndex((prev) => (prev + 1) % insights.length);
    };

    if (insights.length === 0) return null;

    const current = insights[currentIndex];

    const getIcon = (title) => {
        const t = title.toLowerCase();
        if (t.includes('hot') || t.includes('temp') || t.includes('evaporat')) return <ThermometerSun className="w-5 h-5" />;
        if (t.includes('nutrient') || t.includes('feed') || t.includes('hungry')) return <Zap className="w-5 h-5" />;
        if (t.includes('root') || t.includes('bacteria')) return <Bug className="w-5 h-5" />;
        if (t.includes('water') || t.includes('ph')) return <Droplets className="w-5 h-5" />;
        return <Activity className="w-5 h-5" />;
    };

    const getColors = (severity) => {
        switch(severity) {
            case 'DANGER': return 'from-rose-500/20 to-red-600/20 border-red-500/50 text-red-100 icon-red-400';
            case 'WARNING': return 'from-amber-500/20 to-orange-600/20 border-orange-500/50 text-orange-100 icon-orange-400';
            case 'INFO':
            default: return 'from-blue-500/20 to-indigo-600/20 border-blue-500/50 text-blue-100 icon-blue-400';
        }
    };

    const colors = getColors(current.severity);

    return (
        <div className={`relative overflow-hidden rounded-2xl border backdrop-blur-xl bg-gradient-to-br shadow-2xl transition-all duration-500 ${colors} mb-6`}>
            {/* Soft pulsing background glow */}
            <div className="absolute -inset-1 bg-white/5 blur-xl animate-pulse rounded-2xl pointer-events-none"></div>
            
            <div className="relative p-5 flex items-start gap-4">
                {/* AI Sparkle Icon with Pulse */}
                <div className="flex flex-col items-center gap-2 mt-1">
                    <div className="relative">
                        <div className="absolute inset-0 rounded-full bg-white/20 animate-ping"></div>
                        <div className="relative z-10 p-2 rounded-full bg-white/10 shadow-inner">
                            <Sparkles className="w-6 h-6 text-yellow-300" />
                        </div>
                    </div>
                </div>

                {/* Content */}
                <div className="flex-1">
                    <div className="flex items-center gap-2 mb-1">
                        <span className="opacity-80">
                            {getIcon(current.title)}
                        </span>
                        <h3 className="font-semibold text-lg tracking-wide text-white drop-shadow-md">
                            {current.title}
                        </h3>
                        {insights.length > 1 && (
                            <span className="ml-auto text-xs font-medium bg-white/10 px-2 py-1 rounded-full">
                                {currentIndex + 1} / {insights.length}
                            </span>
                        )}
                    </div>
                    
                    <p className="text-sm font-medium leading-relaxed opacity-90 drop-shadow-sm pr-6">
                        {current.message}
                    </p>

                    {insights.length > 1 && (
                        <button 
                            onClick={nextInsight}
                            className="mt-3 text-xs font-semibold uppercase tracking-wider flex items-center gap-1 hover:text-white transition-colors opacity-80 hover:opacity-100"
                        >
                            Next Insight <ChevronRight className="w-4 h-4" />
                        </button>
                    )}
                </div>

                {/* Dismiss Button */}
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
