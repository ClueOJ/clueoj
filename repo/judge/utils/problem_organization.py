from django.db.models import OuterRef, Subquery


def problem_organization(outer_field='pk', field='organization_id'):
    """Attribute a problem to the first attached organization by primary key."""
    from judge.models import Problem

    memberships = Problem.organizations.through.objects.filter(
        problem_id=OuterRef(outer_field),
    ).order_by('organization_id')
    return Subquery(memberships.values(field)[:1])
