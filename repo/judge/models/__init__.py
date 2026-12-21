from reversion import revisions

from judge.models.choices import ACE_THEMES, EFFECTIVE_MATH_ENGINES, MATH_ENGINES_CHOICES, TIMEZONE
from judge.models.comment import Comment, CommentLock, CommentVote
from judge.models.contest import Contest, ContestAnnouncement, ContestJudgingPriority, ContestMoss, \
    ContestParticipation, ContestProblem, ContestPublicRankingLink, ContestSubmission, ContestTag, Rating
from judge.models.exam import ExamOfflineAttempt, ExamOfflineAttemptProblem, ExamOfflineSubmission
from judge.models.exam import ExamCategory, ExamHostLocation, ExamProvince, ExamScoreMilestone, ExamTag, \
    ExamTagProblemPoint, ExamUserProgress
from judge.models.external_judge import ExternalJudgeConfig, ExternalProblem, ExternalSubmission
from judge.models.judging_usage import JudgingUsageDaily
from judge.models.interface import BlogPost, BlogVote, MiscConfig, NavigationBar, PinnedProblem, SiteContentSettings, \
    validate_regex
from judge.models.invocation import ProblemInvocation, ProblemInvocationItem, ProblemInvocationSource
from judge.models.mcp import MCPAction, MCPRequestLog, MCPSubmission, MCPToken
from judge.models.notification import Notification, NotificationDispatch
from judge.models.problem import LanguageLimit, License, Problem, ProblemClarification, ProblemGroup, \
    ProblemTranslation, ProblemType, Solution, SubmissionSourceAccess, TranslatedProblemQuerySet
from judge.models.problem_data import CHECKERS, ProblemData, ProblemDataManifest, ProblemTestCase, ProblemTestDataUsage, \
    problem_data_storage, problem_directory_file
from judge.models.profile import Badge, Organization, OrganizationRequest, Profile, WebAuthnCredential
from judge.models.runtime import Judge, Language, RuntimeVersion
from judge.models.storage import StorageEvictionRule, StorageOrganizationUsage, StorageProblemUsage, \
    StorageSystemStatus, StorageUsageSample
from judge.models.streak import (StreakContribution, StreakDay, StreakProblemState,
                                StreakRebuildRequest, StreakRun, StreakSummary,
                                StreakEpoch, StreakEvent, StreakProgress)
from judge.models.submission import SUBMISSION_RESULT, Submission, SubmissionBatchResult, SubmissionSource, SubmissionTestCase
from judge.models.ticket import GeneralIssue, Ticket, TicketMessage

revisions.register(Profile, exclude=['points', 'last_access', 'ip', 'rating'])
revisions.register(Problem, follow=['language_limits'])
revisions.register(LanguageLimit)
revisions.register(Contest, follow=['contest_problems'])
revisions.register(ContestProblem)
revisions.register(Organization)
revisions.register(BlogPost)
revisions.register(Solution)
revisions.register(Judge, fields=['name', 'created', 'auth_key', 'description'])
revisions.register(Language)
revisions.register(Comment, fields=['author', 'time', 'page', 'score', 'body', 'hidden', 'parent'])
revisions.register(ExamTag, follow=['problem_points', 'score_milestones'])
revisions.register(ExamScoreMilestone)
revisions.register(ExamCategory)
revisions.register(ExamProvince)
revisions.register(ExamHostLocation)
revisions.register(ExamTagProblemPoint)
revisions.register(ExamUserProgress)
del revisions

from judge.models.batch_submit import SubmissionBatch, SubmissionBatchItem
