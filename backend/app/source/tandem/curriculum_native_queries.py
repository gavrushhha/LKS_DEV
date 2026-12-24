"""Запросы к исходным строкам, рабочим планам и общему блоку Тандема."""

ASSIGNMENTS = """
    SELECT assignment.id, assignment.student_id, assignment.block_id, assignment.customeduplan_id,
           assignment.guid_p AS plan_guid, version.guid_p AS version_guid,
           version.loadpresentationinweeks_p AS load_in_weeks,
           (version.hoursi_p IS TRUE OR version.hourse_p IS TRUE) AS separate_load_parts,
           (block.eduplanversion_id = version.id AND
            (assignment.customeduplan_id IS NULL OR individual.epvblock_id = block.id)) AS consistent_block,
           CASE WHEN common.n = 1 AND specialization.id IS NOT NULL
                 AND NOT EXISTS (
                     SELECT 1 FROM public.epp_epvrow_base_t AS own
                     JOIN public.epp_epvrowterm_t AS own_term ON own_term.row_id = own.id
                     WHERE own.owner_id = block.id
                 ) THEN common.id END AS regular_block_id,
           transaction_timestamp() AS observed_at
    FROM public.personrole_t AS role
    JOIN public.student_t AS student ON student.id = role.id
    JOIN public.epp_student_eduplanversion_t AS assignment ON assignment.student_id = student.id
    LEFT JOIN public.epp_eduplan_ver_t AS version ON version.id = assignment.eduplanversion_id
    LEFT JOIN public.epp_eduplan_verblock_t AS block ON block.id = assignment.block_id
    LEFT JOIN public.epp_eduplan_verblock_s_t AS specialization ON specialization.id = block.id
    LEFT JOIN public.epp_custom_eduplan_t AS individual ON individual.id = assignment.customeduplan_id
    LEFT JOIN LATERAL (
        SELECT count(*) AS n, min(candidate.id) AS id
        FROM public.epp_eduplan_verblock_t AS candidate
        JOIN public.epp_eduplan_verblock_r_t AS regular ON regular.id = candidate.id
        WHERE candidate.eduplanversion_id = version.id
    ) AS common ON TRUE
    WHERE role.guid_p = $1 AND assignment.removaldate_p IS NULL
    LIMIT 2
"""

PROGRAM = """
    SELECT school.guid_p
    FROM public.epp_student_eduplanversion_t AS assignment
    JOIN public.student_t AS student ON student.id = assignment.student_id
    JOIN public.epp_eduplan_ver_t AS version ON version.id = assignment.eduplanversion_id
    JOIN public.epp_eduplan_prof_t AS profile ON profile.id = version.eduplan_id
    JOIN public.educationorgunit_t AS unit ON unit.id = student.educationorgunit_id
    JOIN public.educationlevelshighschool_t AS school ON school.id = unit.educationlevelhighschool_id
    WHERE assignment.id = $1 AND school.allowstudents_p IS TRUE AND school.closedate_p IS NULL
          AND school.eduprogramsubject_id = profile.programsubject_id AND school.guid_p IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM public.educationlevelshighschool_t AS other
              WHERE other.guid_p = school.guid_p AND other.id <> school.id
          )
    LIMIT 2
"""

CREDIT_TRANSFERS = """
    SELECT EXISTS (
        SELECT 1
        FROM public.epp_student_eduplanversion_t AS assignment
        JOIN public.session_doc_transfer_t AS document ON document.targetstudent_id = assignment.student_id
        JOIN public.session_doc_slot_t AS slot ON slot.document_id = document.id
        JOIN public.session_mark_t AS mark ON mark.slot_id = slot.id
        JOIN public.session_transfer_op_t AS operation ON operation.targetmark_id = mark.id
        LEFT JOIN public.epp_student_wpe_part_t AS part ON part.id = slot.studentwpecaction_id
        LEFT JOIN public.epp_student_wpe_t AS target ON target.id = part.studentwpe_id
        LEFT JOIN public.epp_year_epp_t AS calendar ON calendar.id = target.year_id
        LEFT JOIN public.educationyear_t AS edu_year ON edu_year.id = calendar.educationyear_id
        WHERE assignment.id = $1 AND (
            target.student_id IS NULL OR (
                target.student_id = assignment.student_id
                AND (edu_year.intvalue_p IS NULL OR edu_year.intvalue_p <= $2)
            )
        )
    ) AS has_transfer
"""

PERIODS = """
    SELECT period.intvalue_p AS term_number, workplan.parent_id AS block_id, link.workplan_id,
           workplan.year_id, workplan.term_id,
           period_items.has_unmatched, period_items.uses_regular_block
    FROM public.epp_student_workplan_t AS link
    LEFT JOIN public.epp_workplan_version_t AS variant ON variant.id = link.workplan_id
    JOIN public.epp_workplan_t AS workplan ON workplan.id = COALESCE(variant.parent_id, link.workplan_id)
    JOIN public.epp_year_epp_t AS calendar ON calendar.id = workplan.year_id
    JOIN public.educationyear_t AS edu_year ON edu_year.id = calendar.educationyear_id
    LEFT JOIN public.term_t AS period ON period.id = workplan.term_id
    LEFT JOIN LATERAL (
        SELECT bool_or(
            (expected_base.owner_id = workplan.parent_id OR
             COALESCE(expected_base.owner_id = $3::bigint, false)) IS NOT TRUE
            OR part.registryelement_id IS NULL
            OR part.registryelement_id IS DISTINCT FROM expected_item.registryelement_id
            OR effective_rows.n <> 1
        ) IS TRUE AS has_unmatched,
        bool_or(expected_base.owner_id = $3::bigint) IS TRUE AS uses_regular_block
        FROM public.epp_wprow_t AS actual
        LEFT JOIN public.epp_wprow_regel_t AS actual_item ON actual_item.id = actual.id
        LEFT JOIN public.epp_epvrow_regel_t AS expected_item ON expected_item.id = actual.sourcerow_id
        LEFT JOIN public.epp_epvrow_base_t AS expected_base ON expected_base.id = expected_item.id
        LEFT JOIN public.epp_c_reg_struct_t AS kind ON kind.id = expected_item.registryelementtype_id
        LEFT JOIN public.epp_reg_element_part_t AS part ON part.id = actual_item.registryelementpart_id
        LEFT JOIN LATERAL (
            SELECT count(*) AS n
            FROM public.epp_epvrow_distr_t AS distribution
            JOIN public.epp_epvrowterm_t AS row_term ON row_term.row_id = distribution.id
            LEFT JOIN public.epp_custom_eduplan_row_term_t AS change
                   ON change.epvrowterm_id = row_term.id AND change.customeduplan_id = $4
            JOIN public.term_t AS effective_term
                 ON effective_term.id = COALESCE(change.newterm_id, row_term.term_id)
            WHERE distribution.id = expected_item.id AND change.excluded_p IS NOT TRUE
                  AND effective_term.intvalue_p = period.intvalue_p
        ) AS effective_rows ON TRUE
        WHERE actual.workplan_id = link.workplan_id
          AND (kind.code_p = 'eppRegistryDiscipline' OR kind.code_p LIKE 'eppRegistryDiscipline.%'
               OR (actual_item.id IS NOT NULL AND
                   (expected_base.id IS NULL OR part.registryelement_id IS NULL))
               OR kind.code_p = 'eppRegistryPractice' OR kind.code_p LIKE 'eppRegistryPractice.%'
               OR kind.code_p = 'eppRegistryAttestation' OR kind.code_p LIKE 'eppRegistryAttestation.%'
               OR kind.code_p IN ('10', '27')
               OR EXISTS (SELECT 1 FROM public.epp_reg_discipline_t AS d
                          WHERE d.id IN (expected_item.registryelement_id, part.registryelement_id))
               OR EXISTS (SELECT 1 FROM public.epp_reg_action_practice_t AS p
                          WHERE p.id IN (expected_item.registryelement_id, part.registryelement_id))
               OR EXISTS (SELECT 1 FROM public.epp_reg_action_attestation_t AS a
                          WHERE a.id IN (expected_item.registryelement_id, part.registryelement_id)))
    ) AS period_items ON TRUE
    WHERE link.studenteduplanversion_id = $1 AND link.removaldate_p IS NULL AND edu_year.intvalue_p = $2
    LIMIT 33
"""

PLAN_ROWS = """
    WITH bindings AS (
        SELECT actual.sourcerow_id, plan.term_id, part.registryelement_id,
               min(part.guid_p) AS part_guid, min(period.guid_p) AS period_guid
        FROM unnest($6::bigint[], $7::bigint[], $8::bigint[]) AS plan(workplan_id, year_id, term_id)
        JOIN public.epp_wprow_t AS actual ON actual.workplan_id = plan.workplan_id
        JOIN public.epp_wprow_regel_t AS record ON record.id = actual.id
        JOIN public.epp_reg_element_part_t AS part ON part.id = record.registryelementpart_id
        JOIN public.epp_student_wpe_t AS work ON work.student_id = $9 AND work.sourcerow_id = actual.id
             AND work.removaldate_p IS NULL
        LEFT JOIN public.epp_year_part_t AS period ON period.year_id = work.year_id
             AND period.part_id = work.part_id AND work.year_id = plan.year_id
             AND work.term_id = plan.term_id AND work.registryelementpart_id = part.id
        GROUP BY actual.sourcerow_id, plan.term_id, part.registryelement_id
        HAVING count(*) = 1
    )
    SELECT row_term.id AS term_row_id, base.id AS row_id, base.guid_p AS item_guid,
           distribution.parent_id, parent_group.id IS NOT NULL AS parent_is_group,
           grouping.id IS NOT NULL AS is_group, grouping.size_p AS group_size,
           registry.id AS registry_id, discipline.id AS discipline_id, practice.id AS practice_id,
           attestation.id AS attestation_id, registry.guid_p AS registry_guid,
           binding.part_guid, binding.period_guid,
           COALESCE(NULLIF(btrim(distribution.title_p), ''), NULLIF(btrim(registry.title_p), '')) AS title,
           kind.code_p AS kind_code, kind.selectedbystudent_p AS selected_by_student,
           base.excludedfromload_p IS TRUE AS outside_load,
           effective_term.intvalue_p AS term_number,
           total.n AS total_count, total.hours, total.has_additional_hours, total.has_recorded_load,
           row_term.labor_p AS labor
    FROM public.epp_epvrow_base_t AS base
    JOIN public.epp_epvrow_distr_t AS distribution ON distribution.id = base.id
    JOIN public.epp_epvrowterm_t AS row_term ON row_term.row_id = distribution.id
    LEFT JOIN public.epp_epvrow_group_im_t AS grouping ON grouping.id = base.id
    LEFT JOIN public.epp_epvrow_group_im_t AS parent_group ON parent_group.id = distribution.parent_id
    LEFT JOIN public.epp_epvrow_regel_t AS record ON record.id = distribution.id
    LEFT JOIN public.epp_c_reg_struct_t AS kind ON kind.id = record.registryelementtype_id
    LEFT JOIN public.epp_reg_base_t AS registry ON registry.id = record.registryelement_id
    LEFT JOIN public.epp_reg_discipline_t AS discipline ON discipline.id = registry.id
    LEFT JOIN public.epp_reg_action_practice_t AS practice ON practice.id = registry.id
    LEFT JOIN public.epp_reg_action_attestation_t AS attestation ON attestation.id = registry.id
    LEFT JOIN public.epp_custom_eduplan_row_term_t AS change
           ON change.epvrowterm_id = row_term.id AND change.customeduplan_id = $2
    LEFT JOIN public.term_t AS base_term ON base_term.id = row_term.term_id
    LEFT JOIN public.term_t AS effective_term
           ON effective_term.id = COALESCE(change.newterm_id, row_term.term_id)
    LEFT JOIN bindings AS binding ON binding.sourcerow_id = base.id
           AND binding.term_id = effective_term.id AND binding.registryelement_id = registry.id
    LEFT JOIN LATERAL (
        SELECT count(*) FILTER (WHERE load_kind.catalogcode_p = 'eppELoadType'
                                 AND load_kind.code_p = '4') AS n,
               max(load.hours_p) FILTER (WHERE load_kind.catalogcode_p = 'eppELoadType'
                                         AND load_kind.code_p = '4') AS hours,
               bool_or(load.hoursi_p <> 0 OR load.hourse_p <> 0)
                   FILTER (WHERE load_kind.catalogcode_p = 'eppELoadType'
                                 AND load_kind.code_p = '4') IS TRUE AS has_additional_hours,
               bool_or(load.hours_p <> 0 OR load.hoursi_p <> 0 OR load.hourse_p <> 0) IS TRUE
                   AS has_recorded_load
        FROM public.epp_epvrowterm_load_t AS load
        JOIN public.epp_c_loadtype_t AS load_kind ON load_kind.id = load.loadtype_id
        WHERE load.rowterm_id = row_term.id
    ) AS total ON TRUE
    WHERE change.excluded_p IS NOT TRUE AND (
        (base.owner_id = $1 AND (effective_term.intvalue_p = ANY($3::integer[]) OR
             (effective_term.intvalue_p IS NULL AND
                (base_term.intvalue_p IS NULL OR base_term.intvalue_p = ANY($3::integer[])))))
        OR (base.owner_id = $4 AND (effective_term.intvalue_p = ANY($5::integer[]) OR
             (effective_term.intvalue_p IS NULL AND
                (base_term.intvalue_p IS NULL OR base_term.intvalue_p = ANY($5::integer[])))))
    )
    ORDER BY base.id, row_term.id
    LIMIT 1001
"""
