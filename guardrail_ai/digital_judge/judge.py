from typing import Any, Dict, List, Optional, Tuple
import math

from guardrail_ai.digital_judge.models import (
    Diagnosis,
    DiagnosisResult,
    EvidenceItem,
    GovernanceAction,
    JudgeDecision,
    Recommendation,
    Severity,
    Urgency,
)



STATUS_WEIGHT = {
    "green": 0.0,
    "normal": 0.0,
    "healthy": 0.0,
    "info": 0.1,
    "no_baseline": 0.25,
    "warning": 0.65,
    "critical": 1.0,
}

DOMAIN_SEVERITY_BUMP = {
    "healthcare": 1,
    "finance": 1,
    "standard": 0,
    "retail": 0,
}

SEVERITY_ORDER = [
    Severity.INFO,
    Severity.LOW,
    Severity.MEDIUM,
    Severity.HIGH,
    Severity.CRITICAL,
]


class DigitalJudge:
    """
    Post-monitoring governance reasoning layer.

    The Digital Judge never computes metrics.
    It consumes Part A outputs and converts them into diagnosis,
    severity, evidence, verdict, and recommended governance action.
    """

    def judge(self, governance_result: Dict[str, Any]) -> Dict[str, Any]:
        decision = self.decide(governance_result)
        return decision.to_dict()

    def decide(self, governance_result: Dict[str, Any]) -> JudgeDecision:
        domain = str(governance_result.get("domain", "standard")).lower()

        metric_status = self._extract_metric_status(governance_result)
        wdag_status = governance_result.get("wdag_status", {}) or {}

        # Narrow optional-vital integration: absence is not evidence of health.
        # Keep existing diagnoses for genuine abnormal signals unchanged.
        source = governance_result.get("metrics") or governance_result.get("threshold_results") or {}
        unavailable = [
            EvidenceItem(signal=name, status=self._status_from_value(result) or "unknown",
                         detail=str(result.get("reason") or "Measurement unavailable"),
                         source="VitalsEngine", strength=0.0)
            for name, result in source.items()
            if isinstance(result, dict) and (
                result.get("availability") in {"NOT_APPLICABLE", "INSUFFICIENT_EVIDENCE", "ERROR"}
                or result.get("status") in {"no_baseline", "unavailable", "error"}
                or self._status_from_value(result) == "error"
            )
        ]
        for source_key in ("metrics", "threshold_results"):
            shap_status = (governance_result.get(source_key) or {}).get("shap_status")
            if isinstance(shap_status, dict) and shap_status.get("available") is False:
                # Suppress both aliases before diagnosis, even if either has a stale value.
                shap_signals = {"shap_importance", "transparency"}
                metric_status.update(dict.fromkeys(shap_signals, "insufficient_evidence"))
                unavailable = [item for item in unavailable if item.signal not in shap_signals]
                unavailable.append(EvidenceItem(
                    "shap_importance", "insufficient_evidence",
                    str(shap_status.get("reason") or "SHAP evidence is explicitly unavailable."),
                    source="VitalsEngine", strength=0.0,
                ))
                break
        for name in ("psi", "linf", "ood_score", "shap_importance", "statistical_parity", "privacy_score"):
            if any(item.signal == name for item in unavailable):
                continue
            entry = source.get(name)
            if not isinstance(entry, dict) or self._status_from_value(entry) not in {"normal", "warning", "critical"}:
                unavailable.append(EvidenceItem(
                    name, "insufficient_evidence", "Required assessment evidence is absent or unavailable.",
                    strength=0.0,
                ))
        findings = self._diagnose(metric_status, wdag_status)
        diagnosis_result = findings[0]
        nodes = wdag_status.get("nodes", wdag_status)
        timed_out = (wdag_status.get("heartbeat_status") == "timeout"
                     or wdag_status.get("heartbeat") == "timeout") or any(
            isinstance(node, dict) and node.get("heartbeat", {}).get("state") == "timed_out"
            for node in nodes.values()
        )
        if timed_out:
            timeout_evidence = EvidenceItem("heartbeat", "warning",
                "Successfully evaluated telemetry has not refreshed the activity timestamp within its timeout. This does not establish an SDK crash.",
                source="HeartbeatMonitor")
            diagnosis_result = DiagnosisResult(
                Diagnosis.TELEMETRY_TIMEOUT if diagnosis_result.diagnosis == Diagnosis.NORMAL else diagnosis_result.diagnosis,
                None if diagnosis_result.diagnosis == Diagnosis.NORMAL else diagnosis_result.confidence,
                ([timeout_evidence] if diagnosis_result.diagnosis == Diagnosis.NORMAL else diagnosis_result.evidence + [timeout_evidence]),
            )
        elif (any(isinstance(node, dict) and node.get("status") == "grey" for node in nodes.values())
              or wdag_status.get("inactive_nodes") or wdag_status.get("zombie_nodes")
              or wdag_status.get("heartbeat_status") in ("lost", "missing", "inactive")
              or wdag_status.get("heartbeat") in ("lost", "missing", "inactive")):
            unavailable.append(EvidenceItem("heartbeat", "insufficient_evidence",
                "Grey node has no confirmed current activity evidence; service failure is not established.", strength=0.0))
        if unavailable and diagnosis_result.diagnosis == Diagnosis.NORMAL:
            observed = [self._metric_evidence(name, metric_status) for name, status in metric_status.items()
                        if status in {"warning", "critical"}]
            evidence = unavailable + observed
            reasons = [item.detail for item in evidence]
            severity = Severity.HIGH if any(item.status == "critical" for item in observed) else (
                Severity.MEDIUM if observed else Severity.LOW)
            recommendation = Recommendation(
                primary_action=GovernanceAction.HUMAN_GOVERNANCE_REVIEW,
                supporting_actions=[], urgency=self._urgency_for(severity),
                owner_hint="Model Owner", rationale=reasons, automation_allowed=False,
            )
            return JudgeDecision(
                diagnosis=Diagnosis.INSUFFICIENT_EVIDENCE, severity=severity, confidence=None,
                reason=reasons, evidence=evidence,
                recommended_action=recommendation.primary_action, recommendation=recommendation,
                verdict="Assessment incomplete: unavailable dimensions have not been evaluated as healthy. Review available signals and missing-evidence reasons.",
                domain=domain,
                findings=[DiagnosisResult(Diagnosis.INSUFFICIENT_EVIDENCE, None, evidence)],
            )

        direct_critical_only = False
        if (diagnosis_result.diagnosis == Diagnosis.NORMAL
                and governance_result.get("evidence_is_current") is not False
                and source.get("evidence_freshness") != "historical"):
            direct_evidence = [
                EvidenceItem("wdag_status", "critical",
                    f"{name} has an unresolved direct-critical WDAG status.", source="WDAG")
                for name, node in nodes.items()
                if isinstance(node, dict)
                and str(node.get("status")).lower() == "critical"
                and str(node.get("direct_status")).lower() == "critical"
            ]
            if direct_evidence:
                direct_critical_only = True
                diagnosis_result = DiagnosisResult(Diagnosis.SYSTEM_INSTABILITY, None, direct_evidence)

        if unavailable:
            diagnosis_result = DiagnosisResult(
                diagnosis=diagnosis_result.diagnosis, confidence=diagnosis_result.confidence,
                evidence=diagnosis_result.evidence + unavailable,
            )
        findings[0] = diagnosis_result
        if governance_result.get("evidence_is_current") is False:
            findings = [DiagnosisResult(item.diagnosis, None, item.evidence) for item in findings]
        diagnosis_result = findings[0]
        severity = self._assess_severity(
            diagnosis=diagnosis_result.diagnosis,
            confidence=diagnosis_result.confidence,
            domain=domain,
            evidence=diagnosis_result.evidence,
        )

        reasons = [item.detail for item in diagnosis_result.evidence]
        recommendation = self._recommend(
            diagnosis=diagnosis_result.diagnosis,
            severity=severity,
            domain=domain,
            reasons=reasons,
            direct_critical_only=direct_critical_only,
        )
        verdict = self._generate_verdict(
            model_id=governance_result.get("model_id"),
            diagnosis=diagnosis_result.diagnosis,
            severity=severity,
            confidence=diagnosis_result.confidence,
            reasons=reasons,
            recommendation=recommendation,
            domain=domain,
        )

        return JudgeDecision(
            diagnosis=diagnosis_result.diagnosis,
            severity=severity,
            confidence=diagnosis_result.confidence,
            reason=reasons,
            evidence=diagnosis_result.evidence,
            recommended_action=recommendation.primary_action,
            recommendation=recommendation,
            verdict=verdict,
            domain=domain,
            findings=findings,
        )

    def _diagnose(
        self,
        metric_status: Dict[str, str],
        wdag_status: Dict[str, Any],
    ) -> List[DiagnosisResult]:
        psi = self._signal_weight(metric_status, "psi")
        ood = self._signal_weight(metric_status, "ood_score")
        linf = self._signal_weight(metric_status, "linf")
        fairness = max(
            self._signal_weight(metric_status, "fairness"),
            self._signal_weight(metric_status, "statistical_parity"),
        )
        privacy = self._signal_weight(metric_status, "privacy_score")
        shap = max(
            self._signal_weight(metric_status, "transparency"),
            self._signal_weight(metric_status, "shap_importance"),
        )
        gini = self._signal_weight(metric_status, "gini")

        heartbeat_lost = self._heartbeat_lost(wdag_status)
        critical_nodes = self._count_wdag_nodes(wdag_status, {"critical"})
        warning_nodes = self._count_wdag_nodes(wdag_status, {"warning"})

        candidates: List[DiagnosisResult] = []

        if heartbeat_lost:
            candidates.append(DiagnosisResult(
                diagnosis=Diagnosis.SDK_FAILURE,
                confidence=0.96,
                evidence=[
                    EvidenceItem(
                        signal="heartbeat",
                        status="critical",
                        detail="Heartbeat monitoring indicates a lost or inactive SDK/node.",
                        source="WDAG",
                        strength=1.0,
                    )
                ],
            ))

            

        if psi >= 0.65 and ood >= 0.65:
            candidates.append(DiagnosisResult(
                diagnosis=Diagnosis.SYSTEMIC_DATA_DRIFT,
                confidence=self._confidence([psi, ood]),
                evidence=[
                    self._metric_evidence("psi", metric_status),
                    self._metric_evidence("ood_score", metric_status),
                ],
            ))

        if ood >= 0.65 and psi < 0.65 and metric_status.get("psi") in {"normal", "warning", "critical"}:
            candidates.append(DiagnosisResult(
                diagnosis=Diagnosis.ADVERSARIAL_PROBE,
                confidence=self._confidence([ood, max(0.35, 1 - psi)]),
                evidence=[
                    self._metric_evidence("ood_score", metric_status),
                    EvidenceItem(
                        signal="psi",
                        status=metric_status.get("psi", "normal"),
                        detail="OOD is elevated while PSI is not elevated, suggesting unusual probes rather than broad drift.",
                        source="VitalsEngine",
                        strength=max(0.35, 1 - psi),
                    ),
                ],
            ))

        if fairness >= 0.65 and psi < 0.65 and metric_status.get("psi") in {"normal", "warning", "critical"}:
            candidates.append(DiagnosisResult(
                diagnosis=Diagnosis.MODEL_BIAS,
                confidence=self._confidence([fairness, max(0.35, 1 - psi)]),
                evidence=[
                    self._metric_evidence("statistical_parity", metric_status),
                    EvidenceItem(
                        signal="psi",
                        status=metric_status.get("psi", "normal"),
                        detail="Fairness is degraded while population drift is not the dominant signal.",
                        source="VitalsEngine",
                        strength=max(0.35, 1 - psi),
                    ),
                ],
            ))

        if privacy >= 0.65:
            candidates.append(DiagnosisResult(
                diagnosis=Diagnosis.PRIVACY_RISK,
                confidence=self._confidence([privacy]),
                evidence=[self._metric_evidence("privacy_score", metric_status)],
            ))

        if linf >= 0.65:
            candidates.append(DiagnosisResult(
                diagnosis=Diagnosis.SECURITY_RISK,
                confidence=self._confidence([linf]),
                evidence=[self._metric_evidence("linf", metric_status)],
            ))

        if shap >= 0.65:
            candidates.append(DiagnosisResult(
                diagnosis=Diagnosis.TRANSPARENCY_DEGRADATION,
                confidence=self._confidence([shap]),
                evidence=[self._metric_evidence("shap_importance", metric_status)],
            ))

        if gini >= 0.65:
            candidates.append(DiagnosisResult(
                diagnosis=Diagnosis.MODEL_PERFORMANCE_ANOMALY,
                confidence=self._confidence([gini]),
                evidence=[self._metric_evidence("gini", metric_status)],
            ))

        if critical_nodes >= 2 and not candidates:
            candidates.append(DiagnosisResult(
                diagnosis=Diagnosis.SYSTEM_INSTABILITY,
                confidence=min(0.98, 0.75 + critical_nodes * 0.08),
                evidence=[
                    EvidenceItem(
                        signal="wdag_status",
                        status="critical",
                        detail=f"{critical_nodes} WDAG nodes are critical, indicating system-level instability.",
                        source="WDAG",
                        strength=1.0,
                    )
                ],
            ))

        

        if not candidates:
            evidence = []
            if warning_nodes:
                evidence.append(EvidenceItem(
                    signal="wdag_status",
                    status="warning",
                    detail=f"{warning_nodes} WDAG nodes are warning but no dominant diagnosis was identified.",
                    source="WDAG",
                    strength=0.5,
                ))
            else:
                evidence.append(EvidenceItem(
                    signal="overall",
                    status="normal",
                    detail="No critical governance pattern was detected from Part A outputs.",
                    source="DigitalJudge",
                    strength=1.0,
                ))

            return [DiagnosisResult(Diagnosis.NORMAL, 0.9, evidence)]

        # Stable sorting preserves the existing primary choice, including ties.
        return sorted(candidates, key=lambda item: item.confidence, reverse=True)

    def _assess_severity(
        self,
        diagnosis: Diagnosis,
        confidence: Optional[float],
        domain: str,
        evidence: List[EvidenceItem],
    ) -> Severity:
        base = {
            Diagnosis.NORMAL: Severity.INFO,
            Diagnosis.SYSTEMIC_DATA_DRIFT: Severity.HIGH,
            Diagnosis.ADVERSARIAL_PROBE: Severity.HIGH,
            Diagnosis.MODEL_BIAS: Severity.HIGH,
            Diagnosis.PRIVACY_RISK: Severity.HIGH,
            Diagnosis.SECURITY_RISK: Severity.HIGH,
            Diagnosis.TRANSPARENCY_DEGRADATION: Severity.MEDIUM,
            Diagnosis.SDK_FAILURE: Severity.CRITICAL,
            Diagnosis.TELEMETRY_TIMEOUT: Severity.LOW,
            Diagnosis.SYSTEM_INSTABILITY: Severity.CRITICAL,
            Diagnosis.MODEL_PERFORMANCE_ANOMALY: Severity.MEDIUM,
        }[diagnosis]

        index = SEVERITY_ORDER.index(base)

        if confidence is not None and confidence < 0.7 and index > 1:
            index -= 1

        if any(item.status == "critical" for item in evidence):
            index = max(index, SEVERITY_ORDER.index(Severity.HIGH))

        index += DOMAIN_SEVERITY_BUMP.get(domain, 0)
        index = min(index, len(SEVERITY_ORDER) - 1)

        return SEVERITY_ORDER[index]

    def _recommend(
        self,
        diagnosis: Diagnosis,
        severity: Severity,
        domain: str,
        reasons: List[str],
        *,
        direct_critical_only: bool = False,
    ) -> Recommendation:
        owner_hint = {
            Diagnosis.SYSTEMIC_DATA_DRIFT: "Data Governance / ML Operations Team",
            Diagnosis.ADVERSARIAL_PROBE: "Security / ML Operations Team",
            Diagnosis.MODEL_BIAS: "Responsible AI / Fairness Review Team",
            Diagnosis.PRIVACY_RISK: "Privacy / Compliance Team",
            Diagnosis.SECURITY_RISK: "Security / ML Operations Team",
            Diagnosis.TRANSPARENCY_DEGRADATION: "Model Explainability Review Team",
            Diagnosis.SDK_FAILURE: "Platform / SDK Operations Team",
            Diagnosis.TELEMETRY_TIMEOUT: "Platform / Model Owner",
            Diagnosis.SYSTEM_INSTABILITY: "ML Platform Incident Team",
            Diagnosis.MODEL_PERFORMANCE_ANOMALY: "Model Owner / ML Operations Team",
            Diagnosis.NORMAL: "Model Owner",
        }[diagnosis]

        action_map: Dict[Diagnosis, Tuple[GovernanceAction, List[GovernanceAction]]] = {
            Diagnosis.TELEMETRY_TIMEOUT: (
                GovernanceAction.CHECK_INFRASTRUCTURE,
                [GovernanceAction.NOTIFY_OWNER],
            ),
            Diagnosis.NORMAL: (
                GovernanceAction.NO_ACTION,
                [],
            ),
            Diagnosis.SYSTEMIC_DATA_DRIFT: (
                GovernanceAction.INVESTIGATE_DRIFT,
                [
                    GovernanceAction.REVIEW_DATA_PIPELINE,
                    GovernanceAction.VALIDATE_INPUT_SOURCE,
                    GovernanceAction.RETRAIN_WITH_RECENT_DATA,
                    GovernanceAction.NOTIFY_OWNER,
                ],
            ),
            Diagnosis.ADVERSARIAL_PROBE: (
                GovernanceAction.SECURITY_INVESTIGATION,
                [
                    GovernanceAction.VALIDATE_INPUT_SOURCE,
                    GovernanceAction.TEMPORARILY_RESTRICT_MODEL,
                    GovernanceAction.NOTIFY_OWNER,
                ],
            ),
            Diagnosis.MODEL_BIAS: (
                GovernanceAction.REVIEW_FAIRNESS,
                [
                    GovernanceAction.RUN_BIAS_AUDIT,
                    GovernanceAction.HUMAN_GOVERNANCE_REVIEW,
                    GovernanceAction.RETRAIN_MODEL,
                    GovernanceAction.NOTIFY_OWNER,
                ],
            ),
            Diagnosis.PRIVACY_RISK: (
                GovernanceAction.REVIEW_PRIVACY_RISK,
                [
                    GovernanceAction.HUMAN_GOVERNANCE_REVIEW,
                    GovernanceAction.TEMPORARILY_RESTRICT_MODEL,
                    GovernanceAction.NOTIFY_OWNER,
                ],
            ),
            Diagnosis.SECURITY_RISK: (
                GovernanceAction.SECURITY_INVESTIGATION,
                [
                    GovernanceAction.ISOLATE_MODEL,
                    GovernanceAction.VALIDATE_INPUT_SOURCE,
                    GovernanceAction.NOTIFY_OWNER,
                ],
            ),
            Diagnosis.TRANSPARENCY_DEGRADATION: (
                GovernanceAction.REVIEW_EXPLAINABILITY,
                [
                    GovernanceAction.HUMAN_GOVERNANCE_REVIEW,
                    GovernanceAction.NOTIFY_OWNER,
                ],
            ),
            Diagnosis.SDK_FAILURE: (
                GovernanceAction.CHECK_INFRASTRUCTURE,
                [
                    GovernanceAction.NOTIFY_OWNER,
                    GovernanceAction.HUMAN_GOVERNANCE_REVIEW,
                ],
            ),
            Diagnosis.SYSTEM_INSTABILITY: (
                GovernanceAction.ISOLATE_MODEL,
                [
                    GovernanceAction.CHECK_INFRASTRUCTURE,
                    GovernanceAction.ROLLBACK_MODEL,
                    GovernanceAction.NOTIFY_OWNER,
                ],
            ),
            Diagnosis.MODEL_PERFORMANCE_ANOMALY: (
                GovernanceAction.HUMAN_GOVERNANCE_REVIEW,
                [
                    GovernanceAction.RETRAIN_MODEL,
                    GovernanceAction.NOTIFY_OWNER,
                ],
            ),
        }

        primary, supporting = action_map[diagnosis]
        urgency = self._urgency_for(severity)

        if direct_critical_only:
            primary, supporting = GovernanceAction.HUMAN_GOVERNANCE_REVIEW, []
        elif domain in {"healthcare", "finance"} and primary != GovernanceAction.NO_ACTION:
            if GovernanceAction.HUMAN_GOVERNANCE_REVIEW not in supporting:
                supporting.append(GovernanceAction.HUMAN_GOVERNANCE_REVIEW)

        return Recommendation(
            primary_action=primary,
            supporting_actions=supporting,
            urgency=urgency,
            owner_hint=owner_hint,
            rationale=reasons,
            automation_allowed=False,
        )
    def _urgency_for(self, severity: Severity) -> Urgency:
        if severity == Severity.CRITICAL:
            return Urgency.IMMEDIATE

        if severity == Severity.HIGH:
            return Urgency.WITHIN_24_HOURS

        if severity == Severity.MEDIUM:
            return Urgency.WITHIN_72_HOURS

        if severity == Severity.LOW:
            return Urgency.ROUTINE

        return Urgency.NONE

    def _generate_verdict(
        self,
        model_id: Optional[str],
        diagnosis: Diagnosis,
        severity: Severity,
        confidence: Optional[float],
        reasons: List[str],
        recommendation: Recommendation,
        domain: str,
    ) -> str:
        model_name = model_id or "The monitored model"
        diagnosis_text = diagnosis.value.replace("_", " ").title()
        action_text = recommendation.primary_action.value.replace("_", " ").lower()

        if diagnosis == Diagnosis.NORMAL:
            return (
                f"The Digital Judge determined that {model_name} is operating within expected "
                "governance limits. No immediate governance intervention is recommended."
            )

        explanation = {
            Diagnosis.SYSTEMIC_DATA_DRIFT:
                "Elevated Population Stability Index and Out-of-Distribution signals indicate significant deviation between production and baseline data distributions.",
            Diagnosis.ADVERSARIAL_PROBE:
                "Out-of-distribution behavior without broad population drift suggests abnormal or potentially adversarial input activity.",
            Diagnosis.MODEL_BIAS:
                "Fairness-related threshold violations indicate potential disparity across protected or sensitive groups.",
            Diagnosis.PRIVACY_RISK:
                "Privacy-related threshold violations indicate elevated governance risk around data exposure or identifiability.",
            Diagnosis.SECURITY_RISK:
                "Security-related threshold violations indicate abnormal model robustness or input integrity risk.",
            Diagnosis.SDK_FAILURE:
                "Heartbeat monitoring indicates telemetry loss or inactive monitoring components.",
            Diagnosis.TELEMETRY_TIMEOUT:
                "Previously observed telemetry is now overdue under the activity timeout. Silence alone does not prove an SDK crash; confirm expected activity and telemetry delivery.",
            Diagnosis.SYSTEM_INSTABILITY:
                "Multiple WDAG components are degraded, indicating possible cascading system instability.",
        }.get(
            diagnosis,
            "The monitoring output indicates a governance-relevant anomaly requiring review.",
        )
        if diagnosis == Diagnosis.SYSTEM_INSTABILITY and recommendation.primary_action == GovernanceAction.HUMAN_GOVERNANCE_REVIEW:
            explanation = " ".join(reasons)

        support = f"Rule-derived support is {confidence:.2f} (not a calibrated probability)." if confidence is not None else "Current assessment support is unavailable."
        return (
            f"The Digital Judge determined that {model_name} is experiencing {diagnosis_text} "
            f"with {severity.value.title()} severity in the {domain} domain. "
            f"{explanation} {support} "
            f"Recommended governance action: {action_text}."
        )

    def _extract_metric_status(self, governance_result: Dict[str, Any]) -> Dict[str, str]:
        metric_status: Dict[str, str] = {}

        for source_key in ("threshold_results", "metrics"):
            source = governance_result.get(source_key, {}) or {}
            for metric_name, value in source.items():
                status = self._status_from_value(value)
                if status is not None:
                    metric_status[metric_name] = status

        return metric_status

    def _status_from_value(self, value: Any) -> Optional[str]:
        if isinstance(value, dict):
            if value.get("availability") not in {None, "AVAILABLE"}:
                return str(value["availability"]).lower()
            status = value.get("status")
            if isinstance(status, str):
                status = status.lower()
                if status in {"normal", "warning", "critical", "green", "healthy"}:
                    measurement = value.get("value")
                    if isinstance(measurement, bool) or not isinstance(measurement, (int, float)) or not math.isfinite(measurement):
                        return "error"
                return status

        if isinstance(value, str):
            lowered = value.lower()
            if lowered in STATUS_WEIGHT:
                return lowered

        return None

    def _signal_weight(self, metric_status: Dict[str, str], metric_name: str) -> float:
        return STATUS_WEIGHT.get(metric_status.get(metric_name, "normal"), 0.0)

    def _metric_evidence(self, metric_name: str, metric_status: Dict[str, str]) -> EvidenceItem:
        status = metric_status.get(metric_name, "normal")
        readable = metric_name.replace("_", " ").upper()
        return EvidenceItem(
            signal=metric_name,
            status=status,
            detail=f"{readable} status is {status}.",
            source="VitalsEngine",
            strength=self._signal_weight(metric_status, metric_name),
        )

    def _confidence(self, weights: List[float]) -> float:
        if not weights:
            return 0.5

        average = sum(weights) / len(weights)
        strongest = max(weights)
        confidence = 0.55 + (average * 0.3) + (strongest * 0.15)
        return round(min(confidence, 0.99), 3)

    def _heartbeat_lost(self, wdag_status: Dict[str, Any]) -> bool:
        # Explicit reported failure remains supported; inactivity alone is not proof.
        if (wdag_status.get("confirmed_sdk_failure") is True
                or wdag_status.get("heartbeat_status") == "critical"
                or wdag_status.get("heartbeat") == "critical"):
            return True
        dead_nodes = wdag_status.get("dead_nodes")
        return isinstance(dead_nodes, list) and len(dead_nodes) > 0

    def _count_wdag_nodes(self, wdag_status: Dict[str, Any], statuses: set) -> int:
        nodes = wdag_status.get("nodes", wdag_status)

        if not isinstance(nodes, dict):
            return 0

        count = 0
        for node_data in nodes.values():
            if isinstance(node_data, dict):
                status = str(node_data.get("status", "")).lower()
            else:
                status = str(node_data).lower()

            if status in statuses:
                count += 1

        return count
